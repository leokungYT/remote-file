"""
=============================================================
  Remote File Manager - Server (เครื่องหลัก)
  รันบนเครื่องหลักเพื่อดูและจัดการไฟล์เครื่องลูกผ่านเว็บ
=============================================================
"""

import os
import re
import sys
import json
import time
import uuid
import shutil
import base64
import hashlib
import logging
import threading
from datetime import datetime
from pathlib import Path

from flask import Flask, render_template_string, request, send_file, jsonify, session, make_response
from flask_socketio import SocketIO, emit, join_room, leave_room

# ─── CONFIG ───────────────────────────────────────────────
SECRET_KEY = os.environ.get("SECRET_KEY", "change-me-to-a-strong-secret-key")
AGENT_SECRET = os.environ.get("AGENT_SECRET", "my-agent-secret-2024")
SERVER_PORT = int(os.environ.get("SERVER_PORT", "5000"))
UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER", "./received_files")
MAX_CHUNK_SIZE = 1024 * 1024  # 1MB chunks for file transfer
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "500"))  # ขนาดไฟล์อัปโหลดสูงสุด (MB)
WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "123456")  # รหัสผ่านเข้าเว็บ (เว้นว่างได้ถ้าไม่ต้องการล็อกอิน)

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# เวลาที่ไฟล์ server.py ถูกเขียนล่าสุด → ใช้เป็น "build stamp" โชว์บนหน้าเว็บ
# (autoupdate-file.bat เขียนทับไฟล์ = mtime เปลี่ยน → เช็กได้ว่า deploy โค้ดใหม่แล้วหรือยัง)
try:
    APP_BUILD = datetime.fromtimestamp(os.path.getmtime(os.path.abspath(__file__))).strftime("%Y-%m-%d %H:%M:%S")
except Exception:
    APP_BUILD = "unknown"

# ─── LOGGING ──────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger(__name__)

# ─── APP ──────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = SECRET_KEY

socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    max_http_buffer_size=int(MAX_UPLOAD_MB * 1024 * 1024 * 1.5),  # base64 (+33%) + framing headroom
    # ใจกว้างมากขึ้น: VPN rotate ของ swap_bot ตัดเน็ตชั่วคราว 10-20s หลาย agents
    # หลุดพร้อมกัน ping_timeout=120 ให้ทนได้ 2 รอบ ping interval
    ping_timeout=120,
    ping_interval=25,
    async_mode="threading"
)

# ─── STATE ────────────────────────────────────────────────
agents = {}           # sid -> agent info
pending_requests = {} # request_id -> {event, data, ...}


# ═══════════════════════════════════════════════════════════
#  AGENT (เครื่องลูก) CONNECTION HANDLING
# ═══════════════════════════════════════════════════════════

@socketio.on("agent_register")
def handle_agent_register(data):
    """เครื่องลูกลงทะเบียนเข้ามา"""
    if data.get("secret") != AGENT_SECRET:
        logger.warning(f"Agent rejected - wrong secret from {request.sid}")
        emit("auth_failed", {"message": "Invalid secret key"})
        return

    agent_id = data.get("agent_id", f"agent-{len(agents)+1}")
    new_name = data.get("name", "")

    # ไม่ลบ connection เก่าที่ agent_id ซ้ำ — เครื่องเดียวอาจเกาะ 2 ทางพร้อมกันได้
    # (Tailscale ตรง + Funnel สำรองตอน VPN/WARP เปิด) เพื่อ redundancy
    # ตัวซ้ำแสดงครั้งเดียวที่ get_agents_list (dedup ตาม agent_id) ส่วน sid ที่หลุดจริง
    # จะโดน disconnect handler เตะออกเอง (zombie ค้างสั้นๆ จนถึง ping timeout ก็ถูก dedup บังไว้)

    agents[request.sid] = {
        "agent_id": agent_id,
        "name": data.get("name", ""),
        "hostname": data.get("hostname", "unknown"),
        "os_info": data.get("os_info", "unknown"),
        "ip": data.get("ip", "unknown"),
        "connected_at": datetime.now().isoformat(),
        "sid": request.sid,
        "allowed_paths": data.get("allowed_paths", []),
        "caps": data.get("caps") or [],       # agent เก่าไม่ส่งมา = ไม่มีความสามารถใหม่
    }
    # จำว่าเครื่องนี้มีไฟล์ backup อะไรพร้อมแบ่งให้เพื่อน + ติดต่อได้ทาง IP ไหนบ้าง
    _peer_note(agent_id, data.get("ips") or [data.get("ip")],
               data.get("peer_port"), data.get("backups"))
    join_room(f"agent_{agent_id}")
    logger.info(f"✅ Agent registered: {agent_id} ({data.get('hostname')}) - SID: {request.sid}")
    emit("registered", {"status": "ok", "agent_id": agent_id})
    # แจ้ง web UI ว่ามีเครื่องลูกใหม่
    socketio.emit("agents_updated", get_agents_list(), room="web_clients")


@socketio.on("disconnect")
def handle_disconnect():
    if request.sid in agents:
        agent = agents.pop(request.sid)
        logger.info(f"❌ Agent disconnected: {agent['agent_id']} ({agent['hostname']})")
        socketio.emit("agents_updated", get_agents_list(), room="web_clients")


@socketio.on("agent_response")
def handle_agent_response(data):
    """รับผลลัพธ์จากเครื่องลูก"""
    req_id = data.get("request_id")
    # เอา request ออกจากคิวเลยหลังตอบ (กัน pending_requests บวมจาก live view/คำสั่งถี่ๆ)
    req = pending_requests.pop(req_id, None)
    # งาน export: เครื่องที่ "ไม่มีโฟลเดอร์ตรง" จะไม่อัป zip มาเลย ถ้ารอแต่ไฟล์จะค้างตลอด
    # เลยนับจากคำตอบของ agent แทน — ตอบแล้วถือว่าเครื่องนั้นจบงาน
    job = export_reqs.pop(req_id, None)
    if job and job in export_jobs:
        info = export_jobs[job]
        info["replied"] += 1
        aid = (req or {}).get("agent_id") or "?"
        info["responded_agents"].add(aid)
        if data.get("error"):
            info["failed"] += 1
            info["failed_agents"].append(aid)
            info["errors"].append(f"{aid}: {str(data.get('error'))[:120]}")
        else:
            info["files"] += int(data.get("files") or 0)
            if int(data.get("files") or 0) == 0:
                  info["no_files"] += 1
                  info["no_file_agents"].append(aid)
            # ขอกรองชื่อไฟล์ไว้ แต่ agent ตัวนี้เก่า (ไม่รู้จัก pats) → มันส่งมาทั้งโฟลเดอร์
            # server จะกรองให้ตอนรวม zip แต่ต้องบอกคนใช้ด้วยว่าเครื่องไหนยังเก่า
            if info.get("pats") and not data.get("pats_ok"):
                aid = (req or {}).get("agent_id") or "?"
                if aid not in info["unfiltered"]:
                    info["unfiltered"].append(aid)
    if req:
        web_sid = req.get("web_sid")
        if web_sid:
            socketio.emit("response_" + req_id, data, room=web_sid)


@socketio.on("upload_progress")
def handle_upload_progress(data):
    """agent รายงานว่ารับไฟล์ไปแล้วกี่ไบต์ → ส่งต่อให้หน้าเว็บโชว์ %"""
    req_id = data.get("request_id")
    req = pending_requests.get(req_id)
    if req:
        req["created_at"] = time.time()
        if req.get("web_sid"):
            socketio.emit("upload_progress_" + req_id, data, room=req["web_sid"])


@socketio.on("file_chunk")
def handle_file_chunk(data):
    """รับ chunk ของไฟล์จากเครื่องลูก"""
    req_id = data.get("request_id")
    if req_id in pending_requests:
        web_sid = pending_requests[req_id].get("web_sid")
        if web_sid:
            socketio.emit("file_chunk_" + req_id, data, room=web_sid)


# ═══════════════════════════════════════════════════════════
#  WEB CLIENT (ผู้ใช้) CONNECTION HANDLING
# ═══════════════════════════════════════════════════════════

@socketio.on("web_register")
def handle_web_register(data):
    """Web client ลงทะเบียน"""
    expected_token = hashlib.sha256((WEB_PASSWORD + SECRET_KEY).encode()).hexdigest() if WEB_PASSWORD else ""
    if WEB_PASSWORD and request.cookies.get("web_auth") != expected_token:
        logger.warning(f"Web client rejected - wrong password from {request.sid}")
        emit("auth_failed", {"message": "Invalid web password. Please refresh and login again."})
        return

    join_room("web_clients")
    join_room(request.sid)
    emit("agents_updated", get_agents_list())
    logger.info(f"🌐 Web client connected: {request.sid}")


@socketio.on("request_list_dir")
def handle_list_dir(data):
    """ร้องขอรายการไฟล์จากเครื่องลูก"""
    req_id = send_to_agent(data["agent_id"], "list_dir", {
        "path": data.get("path", ""),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})
        _emit_sent(None, data, "offline")


@socketio.on("request_download")
def handle_download(data):
    """ร้องขอดาวน์โหลดไฟล์จากเครื่องลูก"""
    req_id = send_to_agent(data["agent_id"], "download_file", {
        "path": data["path"],
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_upload")
def handle_upload(data):
    """ส่งไฟล์ไปเครื่องลูก (แบบก้อนเดียว - ใช้กับไฟล์เล็ก)"""
    req_id = send_to_agent(data["agent_id"], "upload_file", {
        "path": data["dest_path"],
        "filename": data["filename"],
        "file_data": data["file_data"],
        "file_size": data.get("file_size", 0),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_upload_start")
def handle_upload_start(data):
    """เริ่มอัปโหลดแบบแบ่ง chunk (ไฟล์ใหญ่)"""
    payload = {
        "path": data["dest_path"],
        "filename": data["filename"],
        "file_size": data.get("file_size", 0),
    }
    # โหมด broadcast: ส่งต่อ base_match/subpath ให้ agent วางไฟล์ในโฟลเดอร์ input-id เอง
    if data.get("base_match") is not None:
        payload["base_match"] = data.get("base_match")
    if data.get("subpath") is not None:
        payload["subpath"] = data.get("subpath")
    req_id = send_to_agent(data["agent_id"], "upload_start", payload, request.sid)
    if req_id:
        emit("upload_ready", {"upload_id": data.get("upload_id"), "request_id": req_id})
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_upload_chunk")
def handle_upload_chunk(data):
    """ส่ง chunk ไฟล์ต่อไปยังเครื่องลูก (ใช้ req_id เดิมของการอัปโหลดนี้)"""
    # ต้องเลือก connection เดียวกับที่ส่ง upload_start (ตัวล่าสุด) — ถ้าเครื่องเคยหลุดแล้วต่อใหม่
    # จะมี sid ค้างอยู่ 2 ตัว ถ้าส่ง chunk ไปตัวเก่า agent ไม่เคยได้รับ → เว็บค้าง "กำลังส่ง..." ตลอด
    target_sid = _latest_agent_sid(data["agent_id"])
    if not target_sid:
        return
    req = pending_requests.get(data["request_id"])
    if req:
        req["created_at"] = time.time()   # อัปโหลดยังเดินอยู่ อย่าให้ cleanup 300 วิ ลบทิ้ง
    socketio.emit("command", {
        "request_id": data["request_id"],
        "action": "upload_chunk",
        "data": {"data": data.get("data", ""), "is_last": data.get("is_last", False)},
    }, room=target_sid)


@socketio.on("request_delete")
def handle_delete(data):
    """ลบไฟล์ในเครื่องลูก"""
    req_id = send_to_agent(data["agent_id"], "delete_file", {
        "path": data["path"],
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_delete_many")
def handle_delete_many(data):
    """ลบหลายไฟล์ในคำสั่งเดียว (เร็วกว่าลบทีละไฟล์)"""
    req_id = send_to_agent(data["agent_id"], "delete_many", {
        "paths": data.get("paths", []),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


# ═══════════════════════════════════════════════════════════
#  WireGuard (VPN แยกจอ) ของบอท LGR - สร้างไฟล์ที่ server แล้วส่งให้แต่ละเครื่อง
#  wg_keys/    : วางไฟล์ .conf จาก Windscribe (1 ไฟล์ต่อ Key Pair, สูงสุด 5) - ห้ามขึ้น git
#  wg_assign.json : เลขเครื่องที่แจกไปแล้ว {agent_id: n} - เครื่องเดิมได้เลขเดิมเสมอ
#  เครื่องที่ใช้กุญแจเดียวกันได้ช่วงเซิร์ฟเวอร์ไม่ทับกัน (start=(n-1)*จำนวนจอ) -> ไม่ชนกัน
# ═══════════════════════════════════════════════════════════
WG_KEYS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wg_keys")
WG_ASSIGN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wg_assign.json")
WG_SERVERLIST_URL = "https://assets.windscribe.com/serverlist/mob-v2/1/0"
WG_COUNTRIES = ["TH", "SG", "HK", "MY", "VN", "JP", "KR", "TW", "ID", "PH", "KH",
                "IN", "AU", "NZ", "AE", "TR", "US", "CA", "GB", "DE", "FR", "NL"]
# ประเทศที่เกมบล็อก IP VPN (ทดสอบ 2026-10-06: Bangkok ออกเน็ตได้ แต่เซิร์ฟเวอร์เกมไม่ตอบ) - ไม่แจกให้เครื่องลูก
# ตัด TH ออกโดยปริยาย — เกมบล็อก IP ไทย (เหตุผลเดิมจาก commit 3bd008f ห้ามเอาออก)
# จะเปลี่ยนรายการค่อยตั้ง env เช่น WG_EXCLUDE="TH,CN" หรือ WG_EXCLUDE="" ถ้าจะเอาไทยกลับมา
WG_EXCLUDE = {c.strip().upper() for c in os.environ.get("WG_EXCLUDE", "TH").split(",") if c.strip()}
_wg_cache = {"t": 0, "groups": None}
_wg_lock = threading.Lock()


def _wg_read_conf(path):
    kv = {}
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
    return kv


def _wg_keys():
    if not os.path.isdir(WG_KEYS_DIR):
        os.makedirs(WG_KEYS_DIR, exist_ok=True)
    keys, seen = [], set()
    for f in sorted(os.listdir(WG_KEYS_DIR)):
        if not f.lower().endswith((".conf", ".txt")):
            continue
        kv = _wg_read_conf(os.path.join(WG_KEYS_DIR, f))
        if all(kv.get(k) for k in ("PrivateKey", "Address", "DNS", "PresharedKey")) and kv["PrivateKey"] not in seen:
            seen.add(kv["PrivateKey"])
            keys.append(kv)
    return keys


def _wg_groups():
    """รายชื่อเซิร์ฟเวอร์ WireGuard ของ Windscribe เรียงตายตัว (ประเทศใกล้ไทยก่อน) - cache 1 ชม.

    *** นับเป็นราย node ไม่ใช่ราย group ***
    ของเดิมใช้ group ละ 1 ตัว (hostname wg_endpoint) ได้แค่ ~199 ตัว
    แต่ 1 group มีได้หลาย node แต่ละ node เป็นคนละเครื่อง คนละ IP รวมแล้ว ~356 IP
    ตรวจแล้วว่า hostname ของ group resolve ออกมาเป็น IP ของ node ในกลุ่มนั้นจริง (8/8)
    เอา IP ของ node มาใส่เป็น Endpoint ตรงๆ ได้เลย -> IP เพิ่มเกือบเท่าตัว

    เรียงแบบวนรอบ: node ตัวแรกของทุกกลุ่มก่อน แล้วค่อยวนตัวที่ 2 ของทุกกลุ่ม ...
    เครื่องที่หยิบช่วงติดกันจึงได้คนละเมืองให้มากที่สุดก่อน ไม่กระจุกอยู่ไม่กี่เมือง
    """
    import urllib.request
    if _wg_cache["groups"] and time.time() - _wg_cache["t"] < 3600:
        return _wg_cache["groups"]
    req = urllib.request.Request(WG_SERVERLIST_URL, headers={"User-Agent": "Mozilla/5.0"})
    data = json.load(urllib.request.urlopen(req, timeout=30))["data"]
    order = {c: i for i, c in enumerate(WG_COUNTRIES)}
    groups = []
    for loc in data:
        cc = loc.get("country_code", "")
        if not loc.get("status", 1) or cc in WG_EXCLUDE:
            continue
        for g in loc.get("groups") or []:
            if g.get("wg_pubkey") and g.get("wg_endpoint") and g.get("nodes"):
                groups.append((order.get(cc, len(order)), cc, g))
    groups.sort(key=lambda x: (x[0], x[1], int(x[2].get("id") or 0)))

    servers, seen_ip = [], set()
    depth = max((len(g.get("nodes") or []) for _o, _c, g in groups), default=0)
    for lvl in range(depth):
        for o, cc, g in groups:
            nodes = g.get("nodes") or []
            if lvl >= len(nodes):
                continue
            ip = nodes[lvl].get("ip3") or nodes[lvl].get("ip")   # WireGuard ฟังที่ ip3 (hostname ของกลุ่ม resolve เป็น ip3) - ip เฉย ๆ ต่อไม่ติด
            if not ip or ip in seen_ip:       # กัน IP ซ้ำข้ามกลุ่ม
                continue
            seen_ip.add(ip)
            servers.append((o, cc, g, ip))
    _wg_cache.update(t=time.time(), groups=servers)
    return servers


def _wg_assign_load():
    try:
        with open(WG_ASSIGN_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _wg_machine_for(agent_id):
    """เลขเครื่องของ agent (แจกครั้งแรกแล้วจำไว้ถาวร)"""
    with _wg_lock:
        a = _wg_assign_load()
        if agent_id not in a:
            used = set(a.values())
            n = 1
            while n in used:
                n += 1
            a[agent_id] = n
            with open(WG_ASSIGN_FILE, "w", encoding="utf-8") as f:
                json.dump(a, f, ensure_ascii=False, indent=1)
        return int(a[agent_id])


WG_HELD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wg_held.json")


def _wg_held_load():
    """IP ที่แต่ละคอมถืออยู่ตอนนี้ {agent_id: {"key": n, "ips": [...]}}"""
    try:
        with open(WG_HELD_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _wg_held_save(d):
    with open(WG_HELD_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)


def _wg_build(agent_id, per, total_machines):
    """สร้างไฟล์ .conf ของเครื่องนี้ -> (machine, key_no, {ชื่อไฟล์: base64}) หรือ raise"""
    keys = _wg_keys()
    if not keys:
        raise RuntimeError("ยังไม่มี Key Pair ที่ server - วางไฟล์ .conf จาก Windscribe ไว้ในโฟลเดอร์ wg_keys/")
    groups = _wg_groups()
    machine = _wg_machine_for(agent_id)
    # +สำรอง 5 ไฟล์ต่อเครื่อง ให้บอทสลับเซิร์ฟเวอร์เองตอนเน็ตหลุดซ้ำ (auto failover) - ช่วงของเครื่องกว้างขึ้นตาม ไม่ทับกัน
    per = max(1, int(per)) + int(os.environ.get("WG_SPARE", "5"))
    total_machines = max(int(total_machines or 0), machine)
    group_size = -(-total_machines // len(keys))            # ปัดขึ้น: กี่เครื่องต่อ 1 กุญแจ
    key_no = min((machine - 1) // group_size, len(keys) - 1)
    kp = keys[key_no]

    # ── แจกเซิร์ฟเวอร์: ไม่จำกัดจำนวนจอ ซ้ำได้ แต่ให้ซ้ำน้อยที่สุด ──
    # เครื่องที่ n กินช่วงต่อจากเครื่องก่อนหน้าแบบวนรอบ ((n-1)*per ไปอีก per ตัว)
    # วิธีนี้ทำให้ทุกเซิร์ฟเวอร์ถูกใช้จำนวนครั้งเท่ากัน (ต่างกันไม่เกิน 1) = ซ้ำน้อยที่สุด
    # เท่าที่เป็นไปได้ ถ้าจอรวมมากกว่าเซิร์ฟเวอร์ที่มี ของเดิมโยน error ทิ้งไปเลย
    # ตอนนี้ปล่อยให้ทำต่อ แล้วบอกใน log ว่าจะซ้ำกี่เท่า
    n_srv = len(groups)
    want = total_machines * per
    if want > n_srv:
        logger.info(f"🔐 wg: จอรวม {want} > เซิร์ฟเวอร์ {n_srv} — เซิร์ฟเวอร์จะถูกใช้ซ้ำ "
                    f"~{want / n_srv:.1f} เท่า (กระจายเท่ากันทุกตัวแล้ว)")
    # ── สุ่ม IP ใหม่ทุกครั้งที่กดสร้าง (เหมือนได้เส้นเน็ตใหม่) ──
    # กันชน: ไม่หยิบ IP ที่คอมอื่น "ที่ใช้กุญแจเดียวกัน" ถืออยู่ (กุญแจ+IP คู่เดียวกันพร้อมกัน = ตีกัน)
    # ไม่ซ้ำชุดเดิมของคอมนี้ถ้ายังมี IP อื่นเหลือ
    import random
    held = _wg_held_load()
    taken = {ip for aid, h in held.items() if aid != agent_id and h.get("key") == key_no for ip in h.get("ips", [])}
    mine_old = set((held.get(agent_id) or {}).get("ips", []))
    pool = [x for x in groups if x[3] not in taken]
    fresh = [x for x in pool if x[3] not in mine_old]
    random.shuffle(fresh)
    rest = [x for x in pool if x[3] in mine_old]
    random.shuffle(rest)
    pick = (fresh + rest)[:per]
    if len(pick) < per:                       # IP ไม่พอ -> ยอมซ้ำ (วนจากทั้งหมด)
        extra = groups[:]
        random.shuffle(extra)
        pick += [extra[i % n_srv] for i in range(per - len(pick))]
    held[agent_id] = {"key": key_no, "ips": [x[3] for x in pick], "t": time.time()}
    _wg_held_save(held)

    files = {}
    for idx, (_, cc, g, node_ip) in enumerate(pick, 1):
        city = (g.get("city") or cc).replace(" ", "-")
        nick = (g.get("nick") or str(g.get("id"))).replace(" ", "-")
        lines = ["[Interface]", f"PrivateKey = {kp['PrivateKey']}", f"Address = {kp['Address']}",
                 f"DNS = {kp['DNS']}", "", "[Peer]", f"PublicKey = {g['wg_pubkey']}",
                 f"AllowedIPs = {kp.get('AllowedIPs', '0.0.0.0/0, ::/0')}",
                 # ใช้ IP ของ node ตรงๆ แทน hostname ของกลุ่ม — hostname เดียวชี้ได้หลาย node
                 # ถ้าใช้ hostname หลายจอในกลุ่มเดียวกันอาจได้ IP ซ้ำกันจากการสุ่มของ DNS
                 f"Endpoint = {node_ip}:443", f"PresharedKey = {kp['PresharedKey']}", ""]
        text = chr(10).join(lines)
        # ใส่เลขลำดับนำหน้า กันชื่อชนเมื่อเซิร์ฟเวอร์เดิมถูกหยิบซ้ำในเครื่องเดียวกัน
        # (เกิดได้เมื่อจอต่อเครื่องมากกว่าจำนวนเซิร์ฟเวอร์) ไม่งั้นไฟล์จะหายไปเงียบๆ
        files[f"{idx:03d}-Windscribe-{city}-{nick}-{node_ip.replace('.', '-')}-WG.conf"] = base64.b64encode(text.encode()).decode()
    return machine, key_no + 1, files


@socketio.on("wg_info")
def handle_wg_info(data=None):
    """ข้อมูลฝั่ง server: จำนวน Key Pair / เลขเครื่องที่แจกไปแล้ว / จำนวนเซิร์ฟเวอร์"""
    try:
        n_srv = len(_wg_groups())
    except Exception as e:
        n_srv = f"โหลดไม่ได้: {e}"
    emit("wg_info_result", {"keys": len(_wg_keys()), "share": 1, "spare": int(os.environ.get("WG_SPARE", "5")), "assign": _wg_assign_load(), "servers": n_srv,
                            "keys_dir": WG_KEYS_DIR})


@socketio.on("request_wg")
def handle_request_wg(data):
    """sub=status|delete -> ส่งต่อให้เครื่องลูก ; sub=regen -> server สร้างไฟล์แล้วส่งให้เขียน"""
    aid = data["agent_id"]
    sub = data.get("sub", "status")
    payload = {"sub": sub, "base_match": data.get("base_match") or "main"}
    if sub == "regen":
        try:
            machine, key_no, files = _wg_build(aid, data.get("per", 15), data.get("total", 30))
        except Exception as e:
            emit("error", {"message": f"[VPN] {aid}: {e}"})
            _emit_sent(None, data, str(e))
            return
        payload = {"sub": "write", "clear": True, "files": files, "machine": machine, "key": key_no,
                   "base_match": payload["base_match"]}
    req_id = send_to_agent(aid, "wg_manage", payload, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{aid}' is offline"})
        _emit_sent(None, data, "offline")


# ═══════════════════════════════════════════════════════════
#  Proxy Split (LGR\main\proxy.txt) — แยกไฟล์ตามเครื่อง ห้ามซ้ำกัน
#  proxy_split/ : วางไฟล์ pc_01.txt, pc_02.txt ... ไว้บน server
#  ตอนส่งจะแปลงชื่อเป็น proxy.txt แล้ววางลงใน LGR\main\proxy.txt ของแต่ละเครื่อง
# ═══════════════════════════════════════════════════════════
PROXY_SPLIT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxy_split")
_proxy_lock = threading.Lock()


def _proxy_natural_key(name):
    s = str(name or "").lower()
    nm = re.search(r"n0*(\d+)", s)
    if nm:
        return (1, int(nm.group(1)), s)
    m = re.search(r"(\d+)", s)
    return (0, int(m.group(1)) if m else 10**9, s)


def _proxy_machine_key(name):
    s = os.path.splitext(str(name or "").strip().lower())[0]
    if not s:
        return None
    nm = re.search(r"n0*(\d+)", s)
    if nm:
        return (1, int(nm.group(1)))
    m = re.search(r"(\d+)", s)
    if m:
        return (0, int(m.group(1)))
    return None


def _proxy_scan_dir():
    os.makedirs(PROXY_SPLIT_DIR, exist_ok=True)
    names = sorted(
        (f for f in os.listdir(PROXY_SPLIT_DIR) if f.lower().endswith(".txt") and os.path.isfile(os.path.join(PROXY_SPLIT_DIR, f))),
        key=_proxy_natural_key,
    )
    seen = set()
    files_info = []
    total_lines = 0
    dup_across = 0
    for f in names:
        p = os.path.join(PROXY_SPLIT_DIR, f)
        try:
            with open(p, "r", encoding="utf-8-sig", errors="replace") as fh:
                lines = [ln.strip() for ln in fh if ln.strip()]
            size = os.path.getsize(p)
        except Exception:
            lines, size = [], 0
        dup_in_file = 0
        for ln in lines:
            if ln in seen:
                dup_in_file += 1
            else:
                seen.add(ln)
        total_lines += len(lines)
        dup_across += dup_in_file
        files_info.append({
            "name": f,
            "lines": len(lines),
            "size": size,
            "dup_lines": dup_in_file,
        })
    return {
        "dir": PROXY_SPLIT_DIR,
        "files": files_info,
        "total_files": len(files_info),
        "total_lines": total_lines,
        "dup_across_files": dup_across,
    }


@socketio.on("proxy_info")
def handle_proxy_info(data=None):
    with _proxy_lock:
        emit("proxy_info_result", _proxy_scan_dir())


@socketio.on("proxy_clear_split")
def handle_proxy_clear_split(data=None):
    with _proxy_lock:
        os.makedirs(PROXY_SPLIT_DIR, exist_ok=True)
        for f in os.listdir(PROXY_SPLIT_DIR):
            if f.lower().endswith(".txt"):
                try:
                    os.remove(os.path.join(PROXY_SPLIT_DIR, f))
                except OSError:
                    pass
        emit("proxy_info_result", _proxy_scan_dir())


@socketio.on("proxy_dedupe_split")
def handle_proxy_dedupe_split(data=None):
    """ลบบรรทัด proxy ที่ซ้ำกันทั้งในไฟล์เดียวกันและข้ามไฟล์ โดยเก็บตัวแรกไว้ตามลำดับไฟล์"""
    with _proxy_lock:
        os.makedirs(PROXY_SPLIT_DIR, exist_ok=True)
        names = sorted(
            (f for f in os.listdir(PROXY_SPLIT_DIR) if f.lower().endswith(".txt") and os.path.isfile(os.path.join(PROXY_SPLIT_DIR, f))),
            key=_proxy_natural_key,
        )
        seen = set()
        for f in names:
            p = os.path.join(PROXY_SPLIT_DIR, f)
            try:
                with open(p, "r", encoding="utf-8-sig", errors="replace") as fh:
                    lines = [ln.strip() for ln in fh if ln.strip()]
                unique = []
                for ln in lines:
                    if ln not in seen:
                        seen.add(ln)
                        unique.append(ln)
                with open(p, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write("\n".join(unique) + ("\n" if unique else ""))
            except Exception:
                pass
        emit("proxy_info_result", _proxy_scan_dir())


@socketio.on("proxy_upload_split")
def handle_proxy_upload_split(data):
    """รับไฟล์เข้า proxy_split/ (หลายไฟล์ .txt / .zip หรือไฟล์เดียวแล้วแบ่งอัตโนมัติไม่ซ้ำ)"""
    import zipfile
    import io
    data = data or {}
    mode = data.get("mode", "files")
    replace = bool(data.get("replace", False))
    with _proxy_lock:
        os.makedirs(PROXY_SPLIT_DIR, exist_ok=True)
        if replace or mode == "split_single":
            for f in os.listdir(PROXY_SPLIT_DIR):
                if f.lower().endswith(".txt"):
                    try:
                        os.remove(os.path.join(PROXY_SPLIT_DIR, f))
                    except OSError:
                        pass
        if mode == "split_single":
            raw = base64.b64decode(data.get("content_b64") or "")
            text = raw.decode("utf-8-sig", errors="replace")
            seen = set()
            unique = []
            for ln in text.splitlines():
                s = ln.strip()
                if s and s not in seen:
                    seen.add(s)
                    unique.append(s)
            per_machine = int(data.get("per_machine") or 0)
            prefix = re.sub(r"[^a-zA-Z0-9_-]", "", str(data.get("prefix") or "pc_")) or "pc_"
            if per_machine > 0:
                chunks = [unique[i:i + per_machine] for i in range(0, len(unique), per_machine)]
                pad = max(2, len(str(len(chunks))))
                for idx_c, chunk in enumerate(chunks, 1):
                    fname = f"{prefix}{idx_c:0{pad}d}.txt"
                    with open(os.path.join(PROXY_SPLIT_DIR, fname), "w", encoding="utf-8", newline="\n") as fh:
                        fh.write("\n".join(chunk) + "\n")
            else:
                count = max(1, min(2000, int(data.get("count") or 25)))
                pad = max(2, len(str(count)))
                base_q, rem = divmod(len(unique), count)
                idx = 0
                for i in range(1, count + 1):
                    take = base_q + (1 if i <= rem else 0)
                    chunk = unique[idx:idx + take]
                    idx += take
                    if not chunk:
                        continue
                    fname = f"{prefix}{i:0{pad}d}.txt"
                    with open(os.path.join(PROXY_SPLIT_DIR, fname), "w", encoding="utf-8", newline="\n") as fh:
                        fh.write("\n".join(chunk) + "\n")
        else:
            for item in (data.get("files") or []):
                fname = os.path.basename(str(item.get("name") or "").replace("\\", "/"))
                raw = base64.b64decode(item.get("content_b64") or "")
                if fname.lower().endswith(".zip"):
                    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                        for zn in zf.namelist():
                            bn = os.path.basename(zn.replace("\\", "/"))
                            if bn and bn.lower().endswith(".txt") and not zn.endswith("/"):
                                with open(os.path.join(PROXY_SPLIT_DIR, bn), "wb") as fh:
                                    fh.write(zf.read(zn))
                elif fname.lower().endswith(".txt"):
                    with open(os.path.join(PROXY_SPLIT_DIR, fname), "wb") as fh:
                        fh.write(raw)
        emit("proxy_info_result", _proxy_scan_dir())


@socketio.on("proxy_prepare_push")
def handle_proxy_prepare_push(data):
    """จับคู่ไฟล์ใน proxy_split/ กับเครื่องที่เลือก (1 ไฟล์ต่อ 1 เครื่อง ห้ามซ้ำกัน) แล้วส่งเนื้อหาเป็น base64"""
    data = data or {}
    agents = data.get("agents") or []
    match_mode = data.get("match_mode") or "name_then_seq"
    with _proxy_lock:
        os.makedirs(PROXY_SPLIT_DIR, exist_ok=True)
        all_files = sorted(
            (f for f in os.listdir(PROXY_SPLIT_DIR) if f.lower().endswith(".txt") and os.path.isfile(os.path.join(PROXY_SPLIT_DIR, f))),
            key=_proxy_natural_key,
        )
        used = set()
        assigned_map = {}

        if match_mode == "broadcast":
            if all_files:
                for a in agents:
                    assigned_map[a.get("agent_id")] = all_files[0]
        else:
            # รอบที่ 1: จับคู่ตามชื่อเครื่อง (pc_01 <-> pc_01.txt หรือ pc_1 <-> pc_01.txt)
            if match_mode != "seq_only":
                stem_map = {os.path.splitext(f)[0].lower(): f for f in all_files}
                key_map = {}
                for f in all_files:
                    k = _proxy_machine_key(f)
                    if k is not None and k not in key_map:
                        key_map[k] = f
                for a in agents:
                    aid = a.get("agent_id")
                    nm = str(a.get("name") or a.get("hostname") or aid or "").strip().lower()
                    picked = None
                    if nm in stem_map and stem_map[nm] not in used:
                        picked = stem_map[nm]
                    else:
                        ak = _proxy_machine_key(nm)
                        if ak is not None and ak in key_map and key_map[ak] not in used:
                            picked = key_map[ak]
                    if picked:
                        used.add(picked)
                        assigned_map[aid] = picked

            # รอบที่ 2: เครื่องที่ยังไม่จับคู่ หยิบไฟล์ที่เหลือเรียงตามลำดับ (ไม่ซ้ำเด็ดขาด)
            if match_mode in ("name_then_seq", "seq_only"):
                rem_files = [f for f in all_files if f not in used]
                rem_idx = 0
                for a in agents:
                    aid = a.get("agent_id")
                    if aid in assigned_map:
                        continue
                    if rem_idx < len(rem_files):
                        picked = rem_files[rem_idx]
                        rem_idx += 1
                        used.add(picked)
                        assigned_map[aid] = picked

        plan = {}
        assigned_cnt = 0
        skipped_cnt = 0
        for a in agents:
            aid = a.get("agent_id")
            src = assigned_map.get(aid)
            if not src:
                plan[aid] = None
                skipped_cnt += 1
                continue
            p = os.path.join(PROXY_SPLIT_DIR, src)
            try:
                with open(p, "rb") as fh:
                    raw = fh.read()
                lines = len([ln for ln in raw.decode("utf-8-sig", errors="replace").splitlines() if ln.strip()])
                plan[aid] = {
                    "source_file": src,
                    "lines": lines,
                    "size": len(raw),
                    "b64": base64.b64encode(raw).decode("ascii"),
                }
                assigned_cnt += 1
            except Exception as e:
                plan[aid] = {"error": str(e), "source_file": src}
                skipped_cnt += 1

        emit("proxy_push_plan", {
            "plan": plan,
            "stats": {
                "assigned": assigned_cnt,
                "skipped": skipped_cnt,
                "total_files": len(all_files),
            },
        })


@socketio.on("request_count_heroes")
def handle_count_heroes(data):
    """ขอให้เครื่องลูกนับไฟล์ตามชื่อฮีโร่ในโฟลเดอร์ found-hero"""
    req_id = send_to_agent(data["agent_id"], "count_heroes", {
        "names": data.get("names", []),
        "subpath": data.get("subpath", "found-hero"),
        "base_match": data.get("base_match", "pes"),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})
        _emit_sent(None, data, "offline")


@socketio.on("request_count_prefix_ids")
def handle_count_prefix_ids(data):
    """ขอให้เครื่องลูกนับ id ตามชื่อฮีโร่หน้าชื่อไฟล์ (Line Ranger — backup-id)"""
    req_id = send_to_agent(data["agent_id"], "count_prefix_ids", {
        "subpath": data.get("subpath", "backup-id"),
        "base_match": data.get("base_match", "main"),
        "exts": data.get("exts", []),
        "by": data.get("by", "filename"),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})
        _emit_sent(None, data, "offline")


@socketio.on("request_list_ids")
def handle_list_ids(data):
    """ขอให้เครื่องลูกดึงรายชื่อ id ในโฟลเดอร์ (เช่น cookie-run\\id-found)

    recursive/exts: ส่งต่อให้ agent ไล่ทะลุโฟลเดอร์ย่อย + กรองนามสกุล
    (rangerinput dashboard ใช้เพื่ออ่าน .xml ที่ครอปไว้ในโฟลเดอร์ย่อยของ input-id)"""
    req_id = send_to_agent(data["agent_id"], "list_ids", {
        "subpath": data.get("subpath", "id-found"),
        "base_match": data.get("base_match", "cookie-run"),
        "recursive": bool(data.get("recursive")),
        "exts": data.get("exts") or [],
        # count_only: dashboard ที่ใช้แค่ตัวเลข ยิงด้วยโหมดนี้ไม่ติดเพดาน MAX_IDS=5000
        "count_only": bool(data.get("count_only")),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})
        _emit_sent(None, data, "offline")


@socketio.on("request_count_folder")
def handle_request_count_folder(data):
    """ขอจำนวนรายการในโฟลเดอร์โดยไม่ขอรายชื่อ/path ที่หน้า dashboard ไม่ได้ใช้"""
    aid = data["agent_id"]
    req_id = send_to_agent(aid, "count_folder", {
        "subpath": data.get("subpath", ""),
        "base_match": data.get("base_match", "pes"),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{aid}' is offline"})
        _emit_sent(None, data, "offline")


@socketio.on("request_rename")
def handle_rename(data):
    """เปลี่ยนชื่อไฟล์ในเครื่องลูก"""
    req_id = send_to_agent(data["agent_id"], "rename_file", {
        "old_path": data["old_path"],
        "new_name": data["new_name"],
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_move")
def handle_move(data):
    """ย้ายไฟล์ในเครื่องลูก"""
    req_id = send_to_agent(data["agent_id"], "move_file", {
        "src_path": data["src_path"],
        "dest_path": data["dest_path"],
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_shutdown")
def handle_shutdown_req(data):
    """สั่งปิดโปรแกรม agent ที่เครื่องลูกจากระยะไกล"""
    req_id = send_to_agent(data["agent_id"], "shutdown", {}, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_reboot_pc")
def handle_reboot_pc_req(data):
    """รีสตาร์ท Windows ของเครื่องลูก (ส่ง cancel: true เพื่อยกเลิกภายในเวลาหน่วง)"""
    req_id = send_to_agent(data["agent_id"], "reboot_pc",
                           {"delay": data.get("delay"), "cancel": bool(data.get("cancel"))},
                           request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_clear_temp")
def handle_clear_temp_req(data):
    """สั่งเครื่องลูกล้าง %TEMP% (ไฟล์ที่ถูกเปิดอยู่จะโดนข้าม)"""
    req_id = send_to_agent(data["agent_id"], "clear_temp",
                           {"min_age": data.get("min_age") or 0},
                           request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_self_update")
def handle_self_update_req(data):
    """สั่งให้ agent ดึงโค้ดใหม่จาก GitHub + รีสตาร์ทตัวเอง"""
    req_id = send_to_agent(data["agent_id"], "self_update", {}, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_mumu")
def handle_mumu_req(data):
    """สั่งเปิด/ปิด/ดึงรายชื่อ MuMu instance ที่เครื่องลูก"""
    req_id = send_to_agent(data["agent_id"], "mumu_control", {
        "sub": data.get("sub"),
        "indices": data.get("indices", []),
        "cols": data.get("cols", 0),        # sub=arrange: จำนวนคอลัมน์ (0 = ให้คำนวณเอง)
        "gap": data.get("gap", 0),          # sub=arrange: ระยะห่างระหว่างจอ (px)
        "size": data.get("size", 0),        # sub=arrange: ความกว้างต่อจอ (0 = ยืดเต็มจอ)
        "mode": data.get("mode", "mumu"),   # sub=arrange: mumu = ปุ่ม Arrange ของ MuMu (sort), grid = ตารางกำหนดเอง
        # sub=display: ตั้งค่าจอ MuMu (ค่าที่ไม่ส่ง/None = ไม่แตะของเดิม)
        "width": data.get("width"), "height": data.get("height"),
        "dpi": data.get("dpi"), "fps": data.get("fps"),
        "cpu": data.get("cpu"), "ram": data.get("ram"),
        "root": data.get("root"), "renderer": data.get("renderer"),
        "keepalive": data.get("keepalive"),   # App running (ให้แอปรันค้างเบื้องหลัง) true/false/None
        "restart": data.get("restart", True),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_mumu_clone")
def handle_mumu_clone_req(data):
    """สั่งงาน clone MuMu (โหลด backup จาก Google Drive + restore หลายจอ) ที่เครื่องลูก"""
    req_id = send_to_agent(data["agent_id"], "mumu_clone", {
        "sub": data.get("sub"),
        "source": data.get("source", "link"),   # server = โหลดจาก server เรา, link = ลิงก์ข้างนอก,
                                                # host = ดึงจากเครื่องที่ระบุ IP เอง
        "host": data.get("host", ""),           # โหมด host: IP เครื่องต้นทาง (ใส่ ip:port ได้)
        "name": data.get("name", ""),           # ชื่อไฟล์ในโฟลเดอร์ mumu-backup (โหมด server)
        "url": data.get("url", ""),
        "count": data.get("count", 1),
        "launch": bool(data.get("launch")),
        "close_first": data.get("close_first", True),   # ปิด MuMu ก่อนเริ่ม
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_run_file")
def handle_run_file_req(data):
    """สั่งรัน/หยุด/ดูสถานะไฟล์ .bat ในโฟลเดอร์โปรเจกต์ที่เครื่องลูก (เช่น pes\\login.bat)"""
    req_id = send_to_agent(data["agent_id"], "run_file", {
        "sub": data.get("sub"),
        "base_match": data.get("base_match", "pes"),
        "name": data.get("name", ""),
        "hidden": bool(data.get("hidden")),
        "force": bool(data.get("force")),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


@socketio.on("request_screenshot")
def handle_screenshot_req(data):
    """สั่งให้ agent จับภาพหน้าจอส่งกลับ (live view / PC monitor)"""
    req_id = send_to_agent(data["agent_id"], "screenshot", {
        "width": data.get("width", 640),
        "quality": data.get("quality", 55),
    }, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data['agent_id']}' is offline"})


# ═══════════════════════════════════════════════════════════
#  UTILITY FUNCTIONS
# ═══════════════════════════════════════════════════════════

def get_agents_list():
    # dedup ตาม agent_id — เครื่องเดียวอาจเกาะหลายทาง (Tailscale + Funnel) แสดงครั้งเดียว (ตัวที่ต่อล่าสุด)
    latest = {}
    for info in agents.values():
        aid = info.get("agent_id")
        cur = latest.get(aid)
        if cur is None or info.get("connected_at", "") >= cur.get("connected_at", ""):
            latest[aid] = info
    return [
        {
            "agent_id": info["agent_id"],
            "name": info.get("name", ""),
            "hostname": info["hostname"],
            "os_info": info["os_info"],
            "ip": info["ip"],
            "connected_at": info["connected_at"],
            "allowed_paths": info.get("allowed_paths", []),
            "caps": info.get("caps") or [],
        }
        for info in latest.values()
    ]


def _emit_sent(req_id, data, error=None):
    """ตอบกลับหน้าเว็บว่าส่งคำสั่งให้เครื่องลูกแล้ว

    ถ้า client แนบ ref มาด้วย = เรียกแบบขนาน (หน้า dashboard ถามหลายเครื่องพร้อมกัน)
    ให้ยิงเป็น event คนละชื่อ "request_sent_ref" เพื่อไม่ให้ไปชนกับตัวรับแบบเก่า
    socket.once('request_sent') ที่ยังมีอยู่อีกหลายที่ในหน้าเว็บ — ตัวเก่าเป็น listener
    ตัวเดียวร่วมกัน ถ้าเห็น event ของงานขนานจะจับคู่ผิดคำสั่ง
    """
    payload = {"request_id": req_id}
    if error:
        payload["error"] = error
    ref = (data or {}).get("ref")
    if ref:
        payload["ref"] = ref
        emit("request_sent_ref", payload)
    else:
        emit("request_sent", payload)


def _latest_agent_sid(agent_id):
    """sid ของ connection ล่าสุดของ agent_id (กันตัวค้างเก่า)"""
    matches = [(info.get("connected_at", ""), sid)
               for sid, info in list(agents.items()) if info.get("agent_id") == agent_id]
    if not matches:
        return None
    matches.sort()
    return matches[-1][1]


def send_to_agent(agent_id, action, data, web_sid):
    """ส่งคำสั่งไปยังเครื่องลูก (เลือก connection ล่าสุดของ agent_id กันตัวค้างเก่า)"""
    target_sid = _latest_agent_sid(agent_id)
    if not target_sid:
        return None

    # กันบวม: ลบ request ที่ค้างนานเกิน 300 วิ (เครื่องที่ตาย/ไม่ตอบกลับ)
    #   ต้องไม่สั้นกว่างานที่นานจริง (ตั้งค่าจอ/รีสตาร์ทหลายสิบจอ) ไม่งั้นจะตัด response
    #   ของงานที่ยัง "ทำอยู่จริง" ทิ้ง แล้วเว็บขึ้น "เครื่องไม่ตอบ" ทั้งที่กำลังทำงาน
    if len(pending_requests) > 40:
        cutoff = time.time() - 300
        for k in [k for k, v in pending_requests.items() if v.get("created_at", 0) < cutoff]:
            pending_requests.pop(k, None)

    req_id = str(uuid.uuid4())[:8]
    pending_requests[req_id] = {
        "action": action,
        "web_sid": web_sid,
        "agent_id": agent_id,
        "created_at": time.time(),
        "completed": False,
    }
    if action == "export_folder":
          # ผูก request กับ job ก่อน emit เพราะ agent ที่ไม่มีไฟล์อาจตอบกลับทันที
        export_reqs[req_id] = data.get("job")

    socketio.emit("command", {
        "request_id": req_id,
        "action": action,
        "data": data,
    }, room=target_sid)

    logger.info(f"📤 Command '{action}' sent to {agent_id} (req: {req_id})")
    return req_id


# ─── Cleanup old requests ────────────────────────────────
def cleanup_pending():
    now = time.time()
    expired = [k for k, v in pending_requests.items() if now - v["created_at"] > 300]
    for k in expired:
        del pending_requests[k]


# ═══════════════════════════════════════════════════════════
#  WEB UI
# ═══════════════════════════════════════════════════════════

@app.route("/")
def index():
    expected_token = hashlib.sha256((WEB_PASSWORD + SECRET_KEY).encode()).hexdigest() if WEB_PASSWORD else ""
    if WEB_PASSWORD and request.cookies.get("web_auth") != expected_token:
        html = render_template_string(LOGIN_HTML)
        return make_response(html)

    html = render_template_string(
        WEB_UI_HTML
        .replace("__MAX_UPLOAD_MB__", str(MAX_UPLOAD_MB))
        .replace("__APP_BUILD__", APP_BUILD)
    )
    # ห้าม browser cache หน้านี้ — ไม่งั้นแก้โค้ด+รีสตาร์ทแล้วยังเห็นหน้าเก่า ต้องคอยกด Ctrl+F5 เอง
    resp = make_response(html)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# ── รูปตัวละคร Line Ranger (img/ranger) ─────────────────────
# ลำดับที่มองหา: env HERO_IMG_PATH > img/ranger ข้างๆ server.py > โฟลเดอร์ LGR/main ที่พบบ่อย
_HERO_IMG_CACHE = {"dir": None, "index": None}


def _hero_img_dir():
    """หาโฟลเดอร์รูปตัวละคร (จำผลไว้ ไม่ต้องไล่หาทุก request)"""
    if _HERO_IMG_CACHE["dir"] and os.path.isdir(_HERO_IMG_CACHE["dir"]):
        return _HERO_IMG_CACHE["dir"]
    here = os.path.dirname(os.path.abspath(__file__))
    home = os.path.expanduser("~")
    cands = []
    env = os.environ.get("HERO_IMG_PATH", "").strip()
    if env:
        cands.append(env)
    cands += [
        os.path.join(here, "img", "ranger"),
        os.path.join(home, "Downloads", "LGR", "img", "ranger"),
        os.path.join(home, "Desktop", "LGR", "img", "ranger"),
        os.path.join(home, "Desktop", "main", "img", "ranger"),
    ]
    for c in cands:
        if c and os.path.isdir(c):
            _HERO_IMG_CACHE["dir"] = c
            _HERO_IMG_CACHE["index"] = None
            return c
    return None


def _hero_img_index(folder):
    """map ชื่อตัวพิมพ์เล็ก -> ชื่อไฟล์จริง (เทียบชื่อแบบไม่สนพิมพ์เล็ก/ใหญ่)"""
    if _HERO_IMG_CACHE["index"] is not None:
        return _HERO_IMG_CACHE["index"]
    idx = {}
    try:
        for fn in os.listdir(folder):
            stem, ext = os.path.splitext(fn)
            if ext.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                idx.setdefault(stem.lower(), fn)
    except Exception:
        pass
    _HERO_IMG_CACHE["index"] = idx
    return idx


@app.route("/hero-img/<path:name>")
def serve_hero_img(name):
    """ส่งรูปตัวละครตามชื่อ เช่น /hero-img/Kafka -> img/ranger/Kafka.png"""
    folder = _hero_img_dir()
    if not folder:
        return ("", 404)
    stem = os.path.splitext(os.path.basename(name))[0].strip()   # basename กัน path traversal
    if not stem:
        return ("", 404)
    fn = _hero_img_index(folder).get(stem.lower())
    if not fn:
        return ("", 404)
    full = os.path.join(folder, fn)
    if not os.path.isfile(full):
        return ("", 404)
    resp = make_response(send_file(full))
    resp.headers["Cache-Control"] = "public, max-age=86400"   # รูปแทบไม่เปลี่ยน ให้ browser cache ไว้
    return resp


@app.route("/hero-img-list")
def serve_hero_img_list():
    """บอกว่ามีรูปตัวไหนบ้าง (ไว้เช็คตอนตั้งค่า)"""
    folder = _hero_img_dir()
    if not folder:
        return jsonify({"folder": None, "names": []})
    return jsonify({"folder": folder, "names": sorted(_hero_img_index(folder).values())})


# ═══════════════════════════════════════════════════════════
#  EXPORT — รวม zip จากหลายเครื่องเป็นไฟล์เดียวให้โหลด
#  เครื่องลูก zip โฟลเดอร์ที่ตรงแล้ว POST มาที่ /export-upload
#  พอครบ (หรือหมดเวลา) ค่อยรวมเป็น zip เดียวที่ /export-download/<job>
# ═══════════════════════════════════════════════════════════
def _pat_norm(x):
    """ตัดช่องว่างออกหมด + เป็นตัวเล็ก → "[7 = 7]" กับ "[7=7]" ถือว่าเหมือนกัน"""
    return re.sub(r"\s+", "", str(x)).lower()


def _pats_keep(name, pats, pats_not, pats_re=None):
    """ชื่อไฟล์นี้ผ่านตัวกรองไหม (ไม่มีตัวกรอง = เอาทุกไฟล์)
       กรองที่ชื่อไฟล์ล้วน ไม่เอาชื่อโฟลเดอร์มาปน เดี๋ยวโฟลเดอร์ชื่อมี [7=7] จะพาไฟล์อื่นติดมา
       pats_re ใช้ตอน substring ไม่แม่นพอ เช่น "stage30" จะไปตรงกับ "stage300" ด้วย"""
    if not pats and not pats_re:
        return True
    base = _pat_norm(str(name).replace("\\", "/").rsplit("/", 1)[-1])
    hit = any(p in base for p in (pats or []))
    if not hit and pats_re:
        for rx in pats_re:
            try:
                if re.search(rx, base, re.I):
                    hit = True
                    break
            except Exception:
                pass
    return (not hit) if pats_not else hit


EXPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_exports")
export_jobs = {}          # job_id -> {"agents": {name: {...}}, "expect": n, "replied": n, ...}
export_reqs = {}          # request_id -> job_id (ไว้รู้ว่าเครื่องไหนตอบงาน export ไหนแล้ว)


def _export_job_dir(job):
    return os.path.join(EXPORT_DIR, os.path.basename(str(job)))


@app.route("/export-upload", methods=["POST"])
def export_upload():
    """รับ zip จากเครื่องลูก (ไฟล์เดียวต่อเครื่อง)"""
    job = request.args.get("job", "")
    agent = request.args.get("agent", "") or "unknown"
    if request.args.get("secret") != AGENT_SECRET:
        return jsonify({"error": "bad secret"}), 403
    if not job or job not in export_jobs:
        return jsonify({"error": "unknown job"}), 404

    d = _export_job_dir(job)
    os.makedirs(d, exist_ok=True)
    safe = "".join(ch for ch in agent if ch.isalnum() or ch in "-_") or "pc"
    path = os.path.join(d, safe + ".zip")

    body = request.get_data()
    need_mb = len(body) // (1024 * 1024) + 1
    free = _free_mb(d)
    # ต้องเหลือที่พอสำหรับไฟล์นี้ + ตอนรวม zip ปลายทาง (เผื่อ 2 เท่า) + กันเหลือ 0 อีก 300 MB
    if free is not None and free < need_mb * 2 + 300:
        _export_cleanup()                      # ลองล้างของเก่าก่อน เผื่อพอ
        free = _free_mb(d)
    if free is not None and free < need_mb + 100:
        msg = (f"เนื้อที่ที่เครื่อง server ไม่พอ: ว่าง {free} MB ต้องใช้อีกอย่างน้อย "
               f"{need_mb + 100} MB — ลบไฟล์ที่เครื่อง server แล้วลองใหม่")
        logger.error(f"💾 export {job}: {msg}")
        return jsonify({"error": msg}), 507

    try:
        with open(path, "wb") as f:
            f.write(body)
    except OSError as e:
        try:
            os.remove(path)                    # ไฟล์ครึ่งๆ ไม่มีประโยชน์ ลบทิ้งคืนที่
        except Exception:
            pass
        msg = f"เขียนไฟล์ที่ server ไม่สำเร็จ: {e} (ว่าง {_free_mb(d)} MB)"
        logger.error(f"💾 export {job}: {msg}")
        return jsonify({"error": msg}), 507

    export_jobs[job]["agents"][agent] = {"file": path, "bytes": os.path.getsize(path)}
    logger.info(f"📦 export {job}: รับ zip จาก {agent} ({os.path.getsize(path)} bytes)")
    return jsonify({"ok": True})


@app.route("/export-download/<job>")
def export_download(job):
    """รวม zip ของทุกเครื่องเป็นไฟล์เดียวแล้วส่งให้โหลด"""
    import zipfile
    info = export_jobs.get(job)
    d = _export_job_dir(job)
    if not info or not os.path.isdir(d):
        return ("ไม่พบงาน export นี้ (อาจหมดอายุแล้ว)", 404)

    pats = info.get("pats") or []
    pats_re = info.get("pats_re") or []
    pats_not = bool(info.get("pats_not"))
    merged = os.path.join(d, "_merged.zip")
    if not os.path.isfile(merged):
        seen = {}
        kept = 0
        with zipfile.ZipFile(merged, "w", zipfile.ZIP_DEFLATED) as out:
            for agent, meta in sorted(info["agents"].items()):
                try:
                    with zipfile.ZipFile(meta["file"], "r") as src:
                        for item in src.infolist():
                            if item.is_dir():
                                continue
                            # กรองซ้ำที่ server — เครื่องที่ยังใช้ agent เก่าส่งมาทั้งโฟลเดอร์
                            # ไฟล์ที่ไม่ตรงแบบที่เลือกจะไม่หลุดเข้า zip ที่โหลด
                            if not _pats_keep(item.filename, pats, pats_not, pats_re):
                                continue
                            kept += 1
                            name = item.filename
                            # ชื่อชนกันข้ามเครื่อง → เติมชื่อเครื่องต่อท้าย ไม่ให้ไฟล์หาย
                            if name in seen:
                                stem, ext = os.path.splitext(name)
                                name = f"{stem}__{agent}{ext}"
                                k = 2
                                while name in seen:
                                    name = f"{stem}__{agent}_{k}{ext}"
                                    k += 1
                            seen[name] = True
                            out.writestr(name, src.read(item.filename))
                except Exception as e:
                    logger.warning(f"  export merge: ข้าม {meta['file']}: {e}")
                else:
                    # รวมเข้า _merged.zip แล้ว ไม่ต้องเก็บ zip รายเครื่องไว้อีก
                    # (ของเดิมเก็บทั้งคู่ = กินที่ 2 เท่าของข้อมูลจริงตอนโหลด)
                    try:
                        os.remove(meta["file"])
                    except Exception:
                        pass
        info["kept"] = kept
        if pats or pats_re:
            logger.info(f"📦 export {job}: กรองแล้วเหลือ {kept} ไฟล์ "
                        f"(pats={pats}{' NOT' if pats_not else ''})")
    label = info.get("label") or "export"
    return send_file(merged, as_attachment=True, download_name=f"{label}.zip",
                     mimetype="application/zip")


@app.route("/export-status/<job>")
def export_status(job):
    info = export_jobs.get(job)
    if not info:
        return jsonify({"error": "unknown job"}), 404
    return jsonify({
        "done": len(info["agents"]),            # เครื่องที่ส่ง zip มาแล้ว
        "replied": info["replied"],             # เครื่องที่ตอบแล้ว (รวมพวกที่ไม่มีไฟล์)
        "expect": info["expect"],
        "no_files": info["no_files"],
        "no_file_agents": [info["agent_names"].get(aid, aid) for aid in info["no_file_agents"]],
        "failed": info["failed"],
        "failed_agents": [info["agent_names"].get(aid, aid) for aid in info["failed_agents"]],
        "pending": max(0, info["expect"] - info["replied"]),
        "pending_agents": [info["agent_names"].get(aid, aid)
               for aid in info["expected_agents"] if aid not in info["responded_agents"]],
        "files": info["files"],
        "bytes": sum(a["bytes"] for a in info["agents"].values()),
        "finished": info["replied"] >= info["expect"],
        "errors": info["errors"][:5],
        "kept": info.get("kept"),                    # จำนวนไฟล์จริงหลังกรอง (รู้ตอนรวม zip)
        "unfiltered": info.get("unfiltered") or [],  # เครื่องที่ยังใช้ agent เก่า (ไม่กรองให้)
    })


def _free_mb(path):
    """เนื้อที่ว่างของไดรฟ์ที่ path นั้นอยู่ (MB) — อ่านไม่ได้คืน None"""
    try:
        return shutil.disk_usage(path).free // (1024 * 1024)
    except Exception:
        return None


def _dir_mb(path):
    try:
        n = 0
        for cur, _d, files in os.walk(path):
            for f in files:
                try:
                    n += os.path.getsize(os.path.join(cur, f))
                except Exception:
                    pass
        return n // (1024 * 1024)
    except Exception:
        return 0


def _export_cleanup(keep=2):
    """เก็บงานล่าสุดไว้ไม่กี่งาน ที่เหลือลบทิ้ง กันดิสก์บวม

    *** สำคัญ: export_jobs อยู่ในแรม พอ server restart (update-server.bat) ของเดิมหายหมด
        โฟลเดอร์ _exports/<job> บนดิสก์เลยกลายเป็น "กำพร้า" ไม่มีใครลบอีกเลย
        งาน export ทีละหมื่นไฟล์กินเป็น GB — สะสมไปเรื่อยจนดิสก์เต็ม (Errno 28)
        ตรงนี้เลยต้องกวาดโฟลเดอร์ที่ไม่มีเจ้าของออกด้วย ไม่ใช่ดูแค่ที่อยู่ในแรม ***
    """
    freed = 0
    try:
        allj = sorted(export_jobs.items(), key=lambda kv: kv[1]["created"])
        olds = allj[:-keep] if keep > 0 else allj      # keep=0 = ลบทุกงาน ([:-0] เป็นลิสต์ว่าง ใช้ไม่ได้)
        for job, _info in olds:
            # อย่าลบงานที่กำลังรันอยู่ (เผื่อกดโหลดหลายเครื่องไล่ๆ กัน)
            if keep > 0 and _info.get("replied", 0) < _info.get("expect", 0) and (time.time() - _info.get("created", 0)) < 1500:
                continue
            d = _export_job_dir(job)
            freed += _dir_mb(d)
            shutil.rmtree(d, ignore_errors=True)
            export_jobs.pop(job, None)
    except Exception:
        pass
    # โฟลเดอร์กำพร้า: มีบนดิสก์แต่ไม่มีใน export_jobs (ค้างจากรอบก่อน restart)
    try:
        for name in os.listdir(EXPORT_DIR):
            d = os.path.join(EXPORT_DIR, name)
            if os.path.isdir(d) and name not in export_jobs:
                freed += _dir_mb(d)
                shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass
    if freed:
        logger.info(f"🧹 ล้าง _exports เก่า คืนเนื้อที่ ~{freed} MB (ว่าง {_free_mb(EXPORT_DIR)} MB)")
    return freed


@socketio.on("request_move_folder")
def handle_request_move_folder(data):
    """โยกไฟล์จากโฟลเดอร์หนึ่งไปอีกโฟลเดอร์ ภายในเครื่องลูกเอง (เช่น no-hero -> check-coin)"""
    send_to_agent(data.get("agent_id"), "move_folder", {
        "from_sub": data.get("from_sub", ""),
        "to_sub": data.get("to_sub", ""),
        "base_match": data.get("base_match", ""),
    }, request.sid)


@socketio.on("request_export")
def handle_request_export(data):
    """เริ่มงาน export: สั่งทุกเครื่องที่เลือก zip โฟลเดอร์ที่ตรงแล้วส่งกลับมา"""
    agent_ids = data.get("agent_ids") or []
    job = uuid.uuid4().hex[:12]
    label = str(data.get("label") or "export").replace("+", "_")
    label = "".join(ch for ch in label if ch.isalnum() or ch in "-_.")[:60].strip(".") or "export"

    pats = [_pat_norm(x) for x in (data.get("pats") or []) if str(x).strip()]
    agent_names = {
      item.get("agent_id"): item.get("name") or item.get("hostname") or item.get("agent_id")
      for item in agents.values()
    }
    export_jobs[job] = {"agents": {}, "expect": len(agent_ids), "replied": 0, "files": 0,
              "no_files": 0, "failed": 0, "no_file_agents": [], "failed_agents": [],
              "expected_agents": [], "responded_agents": set(), "agent_names": agent_names,
                        "errors": [], "created": time.time(), "label": label,
                        "pats": pats, "pats_re": [str(x) for x in (data.get("pats_re") or []) if str(x).strip()],
                        "pats_not": bool(data.get("pats_not")),
                        "unfiltered": [], "kept": None}
    os.makedirs(_export_job_dir(job), exist_ok=True)
    _export_cleanup()

    sent = 0
    for aid in agent_ids:
        rid = send_to_agent(aid, "export_folder", {
            "subpath": data.get("subpath", "backup-id"),
            "base_match": data.get("base_match", "main"),
            "group": data.get("group", "ALL"),
            "mode": data.get("mode", "combo"),
            "key": data.get("key", ""),
            "groups": data.get("groups"),
            "names": data.get("names") or [],
            "match": data.get("match", "only"),
            "submode": data.get("submode", "combo"),
            "pats": data.get("pats") or [],
            "pats_re": data.get("pats_re") or [],
            "pats_not": bool(data.get("pats_not")),
            "move": bool(data.get("move")),
            "job": job,
        }, request.sid)
        if rid:
            sent += 1
            export_jobs[job]["expected_agents"].append(aid)
    export_jobs[job]["expect"] = sent
    emit("export_started", {"job": job, "expect": sent})


# ═══════════════════════════════════════════════════════════
#  BALANCE — แบ่งไฟล์ input-id ให้เฉลี่ยข้ามเครื่อง (agent → server → agent)
#  pull: เครื่องต้นทาง zip N ไฟล์ อัปมาที่ /balance-upload (job) แล้วลบต้นทาง
#  push: เครื่องปลายทางโหลด zip จาก /balance-download/<job> แล้วแตกลง input-id
# ═══════════════════════════════════════════════════════════
BALANCE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_balance")


def _balance_path(job):
    safe = "".join(ch for ch in str(job) if ch.isalnum() or ch in "-_")
    return os.path.join(BALANCE_DIR, safe + ".zip") if safe else None


def _balance_cleanup(max_age=3600):
    """ลบไฟล์แบ่งที่ค้างเกิน 1 ชม. กันดิสก์บวม"""
    try:
        now = time.time()
        for f in os.listdir(BALANCE_DIR):
            p = os.path.join(BALANCE_DIR, f)
            if os.path.isfile(p) and now - os.path.getmtime(p) > max_age:
                os.remove(p)
    except Exception:
        pass


@app.route("/balance-upload", methods=["POST"])
def balance_upload():
    """รับ zip ไฟล์ที่ย้ายออกจากเครื่องต้นทาง (พักไว้รอเครื่องปลายทางมาโหลด)"""
    if request.args.get("secret") != AGENT_SECRET:
        return jsonify({"error": "bad secret"}), 403
    path = _balance_path(request.args.get("job", ""))
    if not path:
        return jsonify({"error": "bad job"}), 400
    os.makedirs(BALANCE_DIR, exist_ok=True)
    _balance_cleanup()
    with open(path, "wb") as f:
        f.write(request.get_data())
    logger.info(f"⚖️ balance upload: {os.path.basename(path)} ({os.path.getsize(path)} bytes)")
    return jsonify({"ok": True})


@app.route("/balance-download/<job>")
def balance_download(job):
    """ส่ง zip ที่พักไว้ให้เครื่องปลายทาง"""
    if request.args.get("secret") != AGENT_SECRET:
        return ("bad secret", 403)
    path = _balance_path(job)
    if not path or not os.path.isfile(path):
        return ("ไม่พบไฟล์แบ่ง (อาจหมดอายุแล้ว)", 404)
    return send_file(path, mimetype="application/zip")


@socketio.on("request_balance")
def handle_request_balance(data):
    """สั่งเครื่องเดียว pull (ย้ายออก) หรือ push (ย้ายเข้า) หนึ่งก้อน"""
    op = data.get("op")
    action = "balance_pull" if op == "pull" else "balance_push"
    payload = {
        "base_match": data.get("base_match", "pes"),
        "subpath": data.get("subpath", "input-id"),
        "job": data.get("job"),
        "count": int(data.get("count") or 0),
        # recursive/exts: ให้ pull ไล่ทะลุโฟลเดอร์ย่อยและเก็บเฉพาะนามสกุลที่ขอ
        # (rangerinput: ไฟล์ .xml ซ้อนในโฟลเดอร์ย่อยของ input-id)
        "recursive": bool(data.get("recursive")),
        "exts": data.get("exts") or [],
    }
    req_id = send_to_agent(data.get("agent_id"), action, payload, request.sid)
    if req_id:
        _emit_sent(req_id, data)
    else:
        emit("error", {"message": f"Agent '{data.get('agent_id')}' is offline"})


# ═══════════════════════════════════════════════════════════
#  MuMu BACKUP — เสิร์ฟไฟล์ .mumudata จาก server ให้เครื่องลูกโหลดตรงๆ
#  เอาไฟล์ไปวางในโฟลเดอร์ mumu-backup ข้างๆ server.py แล้วเลือกจากหน้าเว็บได้เลย
#  (เร็วกว่า Google Drive มากถ้าอยู่วง LAN เดียวกัน และไม่ติดโควต้าดาวน์โหลด)
# ═══════════════════════════════════════════════════════════
MUMU_BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mumu-backup")
os.makedirs(MUMU_BACKUP_DIR, exist_ok=True)


def _mumu_backup_files():
    """รายชื่อไฟล์ backup ที่วางไว้ให้เครื่องลูกโหลด"""
    out = []
    try:
        for name in sorted(os.listdir(MUMU_BACKUP_DIR)):
            full = os.path.join(MUMU_BACKUP_DIR, name)
            if os.path.isfile(full) and name.lower().endswith((".mumudata", ".zip")):
                out.append({"name": name, "size": os.path.getsize(full)})
    except Exception as e:
        logger.warning(f"อ่านโฟลเดอร์ mumu-backup ไม่ได้: {e}")
    return out


# จำกัดจำนวนเครื่องที่โหลดไฟล์พร้อมกัน — ไฟล์ backup ใหญ่หลาย GB
# ถ้าปล่อยให้ 25 เครื่องรุมโหลดพร้อมกัน server จะรับ connection ไม่ไหวแล้วพังทั้งกอง
# เครื่องที่มาไม่ทันคิวจะได้ 503 + Retry-After แล้ว agent จะรอแล้วค่อยกลับมาใหม่เอง
# ตั้งไว้น้อยๆ ตั้งใจ: เน็ตขาออกเครื่องแม่มีเท่าเดิม ปล่อยพร้อมกันเยอะ = ช้าเท่ากันหมด
# ปล่อยทีละ 2 เครื่องให้จบเร็ว แล้วปล่อยให้เครื่องที่ได้ไฟล์แล้วไปกระจายต่อกันเอง (เร็วกว่ามาก)
MUMU_MAX_DOWNLOADS = int(os.environ.get("MUMU_MAX_DOWNLOADS", "2"))
_dl_sem = threading.Semaphore(MUMU_MAX_DOWNLOADS)
_dl_lock = threading.Lock()
_dl_active = {"n": 0}


def _dl_slot_release():
    with _dl_lock:
        _dl_active["n"] = max(0, _dl_active["n"] - 1)
    _dl_sem.release()


@app.route("/mumu-backup/<path:name>")
def serve_mumu_backup(name):
    """ให้เครื่องลูกโหลดไฟล์ backup (ต้องมี secret ตรงกับ agent ถึงจะโหลดได้)"""
    import hmac
    if not hmac.compare_digest(request.args.get("secret", ""), AGENT_SECRET):
        return ("forbidden", 403)
    safe = os.path.basename(name)            # กัน path traversal
    full = os.path.join(MUMU_BACKUP_DIR, safe)
    if not os.path.isfile(full):
        return ("not found", 404)

    if not _dl_sem.acquire(blocking=False):
        resp = make_response("busy", 503)
        resp.headers["Retry-After"] = "30"
        return resp
    with _dl_lock:
        _dl_active["n"] += 1
        active = _dl_active["n"]
    logger.info(f"⬇️  ส่งไฟล์ {safe} ให้ {request.remote_addr} "
                f"(กำลังโหลดพร้อมกัน {active}/{MUMU_MAX_DOWNLOADS})")
    try:
        # conditional=True → รองรับ Range ให้โหลดต่อได้ถ้าหลุดกลางคัน
        resp = send_file(full, as_attachment=True, download_name=safe, conditional=True)
    except Exception:
        _dl_slot_release()
        raise
    resp.call_on_close(_dl_slot_release)     # คืนคิวเมื่อส่งไฟล์เสร็จ/ลูกค้าตัดสาย
    return resp


def _mumu_peer_only_files(exclude):
    """ไฟล์ที่ 'เครื่องลูก' มีอยู่แล้ว แต่บน server ไม่มี

       มีไว้เพื่อกรณีที่เน็ต/Wi-Fi ของเครื่องแม่อ่อนกว่าเครื่องลูก จะได้ไม่ต้อง
       ลากไฟล์หลาย GB เข้าเครื่องแม่ก่อน — ให้เครื่องหนึ่งโหลดจากเน็ตครั้งเดียว
       แล้วที่เหลือดูดจากเพื่อนผ่าน LAN ได้เลย (agent เลือกเพื่อนก่อน server อยู่แล้ว)"""
    online = {a.get("agent_id") for a in agents.values()}
    tally = {}
    for aid, info in peer_have.items():
        if aid not in online:
            continue
        for name, size in (info.get("files") or {}).items():
            name = str(name)
            if name in exclude or not name.lower().endswith((".mumudata", ".zip")):
                continue
            e = tally.setdefault(name, {"name": name, "size": 0, "peers": 0, "source": "peer"})
            e["peers"] += 1
            e["size"] = max(e["size"], int(size or 0))
    return sorted(tally.values(), key=lambda x: x["name"])


@socketio.on("request_mumu_files")
def handle_mumu_files_req(data=None):
    """หน้าเว็บขอรายชื่อไฟล์ backup — ทั้งที่อยู่บน server และที่อยู่บนเครื่องลูก"""
    on_server = _mumu_backup_files()
    for f in on_server:
        f["source"] = "server"
    peers_only = _mumu_peer_only_files({f["name"] for f in on_server})
    emit("mumu_files", {"files": on_server + peers_only,
                        "folder": MUMU_BACKUP_DIR,
                        "peer_count": len(peers_only)})


# ─── ทะเบียนว่าเครื่องลูกตัวไหนมีไฟล์ backup อะไรแล้วบ้าง (ไว้ให้เพื่อนมาดูดต่อ) ───
peer_have = {}        # agent_id -> {"ips": [...], "port": N, "files": {name: size}}


def _peer_note(agent_id, ips, port, files):
    if not agent_id:
        return
    peer_have[agent_id] = {
        "ips": [i for i in (ips or []) if i and not str(i).startswith("127.")],
        "port": port or 5010,
        "files": {f.get("name"): f.get("size") for f in (files or []) if f.get("name")},
    }


@socketio.on("agent_have")
def handle_agent_have(data):
    """เครื่องลูกรายงานว่ามีไฟล์ backup อะไรพร้อมแบ่งให้เพื่อนบ้าง"""
    if data.get("secret") != AGENT_SECRET:
        return
    _peer_note(data.get("agent_id"), data.get("ips"), data.get("port"), data.get("files"))


@socketio.on("request_host_files")
def handle_host_files_req(data=None):
    """หน้าเว็บถามว่า 'เครื่องที่ IP นี้มีไฟล์อะไรพร้อมให้ดึงบ้าง'

       ตอบจากทะเบียนที่ agent รายงานไว้ตอน register ซึ่งนับเฉพาะไฟล์ที่โหลด
       ครบแล้วเท่านั้น (ไฟล์ .part ที่ยังโหลดไม่จบจะไม่อยู่ในนี้ และดึงไม่ได้)"""
    host = str((data or {}).get("host") or "").strip()
    for pre in ("http://", "https://"):
        if host.lower().startswith(pre):
            host = host[len(pre):]
    host = host.strip("/").split("/")[0].split(":")[0]
    if not host:
        emit("host_files", {"error": "ยังไม่ได้ใส่ IP เครื่องต้นทาง"})
        return

    online = {a.get("agent_id"): a for a in agents.values()}
    for aid, info in peer_have.items():
        if host not in (info.get("ips") or []):
            continue
        a = online.get(aid) or {}
        emit("host_files", {
            "host": host,
            "agent_id": aid,
            "name": a.get("name") or a.get("hostname") or aid,
            "online": aid in online,
            "port": info.get("port"),
            "files": [{"name": k, "size": v}
                      for k, v in sorted((info.get("files") or {}).items())],
        })
        return
    emit("host_files", {"host": host,
                        "error": f"ไม่รู้จักเครื่องที่ IP {host} — ต้องเป็นเครื่องลูก "
                                 f"ที่เคยต่อเข้า server นี้ (ลอง IP อื่นของเครื่องนั้น)"})


@app.route("/mumu-peers/<path:name>")
def serve_mumu_peers(name):
    """เครื่องลูกถามว่า 'ใครมีไฟล์นี้แล้วบ้าง' จะได้ไปดูดจากเพื่อนแทนที่จะรุมเครื่องแม่"""
    import hmac
    if not hmac.compare_digest(request.args.get("secret", ""), AGENT_SECRET):
        return ("forbidden", 403)
    safe = os.path.basename(name)
    online = {a.get("agent_id") for a in agents.values()}
    want = os.path.getsize(os.path.join(MUMU_BACKUP_DIR, safe)) \
        if os.path.isfile(os.path.join(MUMU_BACKUP_DIR, safe)) else None
    peers = []
    for aid, info in peer_have.items():
        if aid not in online:                  # เครื่องที่หลุดไปแล้ว ไม่ต้องแนะนำ
            continue
        size = info["files"].get(safe)
        if size is None or (want and size != want):   # ต้องมีไฟล์ครบขนาดเท่ากันเท่านั้น
            continue
        peers.append({"agent_id": aid, "ips": info["ips"], "port": info["port"]})
    return jsonify({"peers": peers, "count": len(peers)})


@app.route("/agent.py")
def serve_agent_py():
    """ให้เครื่องลูกดาวน์โหลด agent.py ตัวล่าสุดจาก server ได้ตรงๆ"""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent.py")
    return send_file(p, mimetype="text/plain", as_attachment=False)


@app.route("/autoupdate.bat")
def serve_autoupdate_bat():
    """ให้เครื่องลูกดาวน์โหลด autoupdate.bat (ตัวติดตั้ง/อัปเดต agent) จาก server"""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autoupdate.bat")
    return send_file(p, mimetype="text/plain", as_attachment=False)


@app.route("/server.py")
def serve_server_py():
    """ให้เครื่องที่จะเป็นแม่ดาวน์โหลด server.py ตัวล่าสุด (ย้ายแม่ไปเครื่องอื่น)"""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")
    return send_file(p, mimetype="text/plain", as_attachment=False)


@app.route("/update-server.bat")
def serve_update_server_bat():
    """ตัวช่วยย้ายแม่: รันที่เครื่องปลายทาง -> ดึง server.py ใหม่ + รีสตาร์ท server"""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "update-server.bat")
    return send_file(p, mimetype="text/plain", as_attachment=False)


@app.route("/login", methods=["POST"])
def login():
    password = request.form.get("password", "")
    if password == WEB_PASSWORD:
        # ล็อกอินสำเร็จ ให้ redirect กลับไปหน้าแรก
        resp = make_response(render_template_string("<script>window.location.href='/';</script>"))
        # บันทึกเป็น Hash ลง cookie เพื่อความปลอดภัยสูงสุด (ไม่เก็บรหัสผ่านตรงๆ)
        auth_token = hashlib.sha256((WEB_PASSWORD + SECRET_KEY).encode()).hexdigest()
        resp.set_cookie("web_auth", auth_token, max_age=60*60*24*30, httponly=True)
        return resp
    else:
        # รหัสผิด
        html = render_template_string(LOGIN_HTML.replace("<!--ERROR-->", "<p style='color:#ef4444; text-align:center; margin-bottom:15px;'>รหัสผ่านไม่ถูกต้อง</p>"))
        return make_response(html)


LOGIN_HTML = r"""
<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Login - Remote File Manager</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Thai:wght@300;400;500;600;700&display=swap');
  body {
    font-family: 'IBM Plex Sans Thai', sans-serif;
    background: #0a0e17;
    color: #e8ecf4;
    display: flex;
    justify-content: center;
    align-items: center;
    min-height: 100vh;
    margin: 0;
  }
  .login-box {
    background: #1a2235;
    padding: 40px;
    border-radius: 12px;
    border: 1px solid #2a3a55;
    box-shadow: 0 10px 25px rgba(0,0,0,0.5);
    width: 100%;
    max-width: 350px;
  }
  h2 { text-align: center; margin-bottom: 25px; font-weight: 600; }
  input[type="password"] {
    width: 100%;
    padding: 12px 15px;
    margin-bottom: 20px;
    border-radius: 8px;
    border: 1px solid #2a3a55;
    background: #111827;
    color: #fff;
    font-size: 16px;
    box-sizing: border-box;
  }
  input[type="password"]:focus {
    outline: none;
    border-color: #3b82f6;
  }
  button {
    width: 100%;
    padding: 12px;
    background: #3b82f6;
    color: white;
    border: none;
    border-radius: 8px;
    font-size: 16px;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.2s;
  }
  button:hover { background: #2563eb; }
</style>
</head>
<body>
  <div class="login-box">
    <h2>🔒 เข้าสู่ระบบ</h2>
    <!--ERROR-->
    <form action="/login" method="POST">
      <input type="password" name="password" placeholder="รหัสผ่าน" required autofocus>
      <button type="submit">ตกลง</button>
    </form>
  </div>
</body>
</html>
"""

# ═══════════════════════════════════════════════════════════
#  HTML TEMPLATE (embedded)
# ═══════════════════════════════════════════════════════════

WEB_UI_HTML = r"""
<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Remote File Manager</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/socket.io/4.7.4/socket.io.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/jszip/3.10.1/jszip.min.js"></script>
<style>
  @import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Thai:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap');

  :root {
    --bg-primary: #0a0e17;
    --bg-secondary: #111827;
    --bg-card: #1a2235;
    --bg-hover: #243049;
    --border: #2a3a55;
    --text-primary: #e8ecf4;
    --text-secondary: #8494ad;
    --text-dim: #556883;
    --accent: #3b82f6;
    --accent-glow: rgba(59, 130, 246, 0.3);
    --success: #22c55e;
    --warning: #f59e0b;
    --danger: #ef4444;
    --folder: #f59e0b;
    --file: #64748b;
  }

  * { margin: 0; padding: 0; box-sizing: border-box; }

  body {
    font-family: 'IBM Plex Sans Thai', sans-serif;
    background: var(--bg-primary);
    color: var(--text-primary);
    min-height: 100vh;
  }

  /* ── HEADER ── */
  .header {
    background: var(--bg-secondary);
    border-bottom: 1px solid var(--border);
    padding: 16px 24px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 12px;
    position: sticky;
    top: 0;
    z-index: 100;
  }
  .header h1 {
    font-size: 20px;
    font-weight: 600;
    display: flex;
    align-items: center;
    gap: 10px;
    flex-shrink: 0;        /* ห้ามบีบชื่อจนตกบรรทัด — ให้แถวปุ่มตัดบรรทัดแทน */
    white-space: nowrap;
  }
  .header h1 .icon { font-size: 24px; }
  .status-badge {
    font-size: 12px;
    padding: 4px 12px;
    border-radius: 20px;
    font-weight: 500;
  }
  .status-online { background: rgba(34,197,94,0.15); color: var(--success); }
  .status-offline { background: rgba(239,68,68,0.15); color: var(--danger); }

  /* ── LAYOUT ── */
  .main-layout {
    display: grid;
    grid-template-columns: 280px 1fr;
    min-height: calc(100vh - 60px);
  }

  /* ── SIDEBAR ── */
  .sidebar {
    background: var(--bg-secondary);
    border-right: 1px solid var(--border);
    padding: 16px;
    overflow-y: auto;
  }
  .sidebar-title {
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 1.5px;
    color: var(--text-dim);
    margin-bottom: 12px;
    font-weight: 600;
  }
  .agent-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px;
    margin-bottom: 10px;
    cursor: pointer;
    transition: all 0.2s;
    position: relative;
  }
  .agent-card:hover { border-color: var(--accent); background: var(--bg-hover); }
  /* ตัวแบ่งหน้าของ sidebar — เครื่องเยอะจะได้ไม่ต้องเลื่อนยาว */
  .agent-pager {
    display: flex; flex-wrap: wrap; gap: 4px; align-items: center;
    margin-bottom: 10px; padding-bottom: 10px; border-bottom: 1px solid var(--border);
  }
  .agent-pager .btn { padding: 5px 9px; font-size: 11px; min-width: 28px; }
  .agent-pager .btn.active { border-color: var(--accent); background: var(--accent); color: #fff; font-weight: 700; }
  .agent-pager .ap-info { font-size: 11px; color: var(--text-dim); margin-left: auto; }
  /* ป้ายบอกว่าโปรเจกต์ถูกล็อกไว้ใช้กับทุกเครื่อง */
  .proj-lock {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 6px 10px; border-radius: 8px; font-size: 12px; font-weight: 600;
    border: 1px solid rgba(16,185,129,0.45); background: rgba(16,185,129,0.08); color: var(--success);
    white-space: nowrap;
  }
  .proj-lock button {
    background: none; border: none; color: var(--text-dim); cursor: pointer;
    font-size: 13px; padding: 0 2px; line-height: 1;
  }
  .proj-lock button:hover { color: var(--danger); }
  .agent-card.active {
    border-color: var(--accent);
    box-shadow: 0 0 0 1px var(--accent), 0 0 20px var(--accent-glow);
  }
  .agent-card .dot {
    width: 8px; height: 8px;
    border-radius: 50%;
    background: var(--success);
    position: absolute;
    top: 14px; right: 14px;
    animation: pulse 2s infinite;
  }
  @keyframes pulse {
    0%, 100% { opacity: 1; }
    50% { opacity: 0.4; }
  }
  .agent-card .power-btn {
    position: absolute;
    bottom: 10px;
    right: 10px;
    width: 28px; height: 28px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: rgba(239,68,68,0.10);
    color: var(--danger);
    font-size: 14px;
    line-height: 1;
    cursor: pointer;
    display: flex; align-items: center; justify-content: center;
    opacity: 0.55;
    transition: opacity 0.15s ease, background 0.15s ease, color 0.15s ease;
  }
  .agent-card:hover .power-btn { opacity: 1; }
  .agent-card .power-btn:hover { background: var(--danger); color: #fff; }
  .agent-card h3 {
    font-size: 14px;
    font-weight: 600;
    margin-bottom: 4px;
  }
  .agent-card .meta {
    font-size: 11px;
    color: var(--text-secondary);
    font-family: 'JetBrains Mono', monospace;
  }
  .no-agents {
    color: var(--text-dim);
    text-align: center;
    padding: 40px 16px;
    font-size: 13px;
    line-height: 1.8;
  }

  /* ── CONTENT AREA ── */
  .content {
    padding: 20px 24px;
    overflow-y: auto;
  }

  /* ── TOOLBAR ── */
  .toolbar {
    display: flex;
    align-items: center;
    gap: 10px;
    margin-bottom: 16px;
    flex-wrap: wrap;
  }
  .breadcrumb {
    display: flex;
    align-items: center;
    gap: 4px;
    flex: 1;
    font-family: 'JetBrains Mono', monospace;
    font-size: 13px;
    color: var(--text-secondary);
    min-width: 200px;
    background: var(--bg-card);
    padding: 8px 14px;
    border-radius: 8px;
    border: 1px solid var(--border);
    overflow-x: auto;
    white-space: nowrap;
  }
  .breadcrumb span {
    cursor: pointer;
    color: var(--accent);
    transition: opacity 0.2s;
  }
  .breadcrumb span:hover { opacity: 0.7; }
  .breadcrumb .sep { color: var(--text-dim); cursor: default; }

  .file-count {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 8px 14px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--bg-card);
    color: var(--text-secondary);
    font-size: 13px;
    white-space: nowrap;
  }
  .file-count b { color: var(--accent); font-size: 15px; }
  .file-count .dim { color: var(--text-dim); }
  .file-count.sel-chip { border-color: var(--accent); background: rgba(59,130,246,0.12); color: var(--accent); }
  .file-count.sel-chip b { color: var(--accent); }
  .file-render-progress { display: flex; align-items: center; gap: 8px; min-width: 230px; flex: 1 1 230px; color: var(--text-secondary); font-size: 12px; }
  .file-render-track { height: 6px; flex: 1; min-width: 70px; overflow: hidden; border-radius: 3px; background: var(--border); }
  .file-render-fill { height: 100%; border-radius: inherit; background: var(--accent); transition: width 0.12s linear; }
  .select-n { display: flex; align-items: center; gap: 6px; }
  .select-n input {
    width: 100px; padding: 8px 10px; background: var(--bg-card);
    border: 1px solid var(--border); border-radius: 8px;
    color: var(--text-primary); font-family: inherit; font-size: 13px;
  }
  .select-n input:focus { outline: none; border-color: var(--accent); }

  /* ── ลากคลุมเลือกไฟล์ (drag-to-select) ── */
  .file-table { user-select: none; -webkit-user-select: none; }  /* กันลากแล้วไปเลือกข้อความแทนติ๊กไฟล์ */
  body.no-select, body.no-select * { user-select: none !important; -webkit-user-select: none !important; }
  .file-table tbody tr[data-row] { cursor: default; }
  .file-table tbody tr:has(.file-check:checked) { background: rgba(59,130,246,0.12); }

  .btn {
    padding: 8px 16px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--bg-card);
    color: var(--text-primary);
    font-size: 13px;
    font-family: inherit;
    cursor: pointer;
    transition: all 0.2s;
    display: flex;
    align-items: center;
    gap: 6px;
    white-space: nowrap;
  }
  .btn:hover { border-color: var(--accent); background: var(--bg-hover); }
  .btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn-primary:hover { background: #2563eb; }
  .btn-danger { border-color: var(--danger); color: var(--danger); }
  .btn-danger:hover { background: rgba(239,68,68,0.1); }
  select.project-select {
    background: var(--bg-card);
    color: var(--text-primary);
    font-weight: 600;
  }
  select.project-select option {
    background: var(--bg-secondary);
    color: var(--text-primary);
  }

  /* ── FILE LIST ── */
  .file-table {
    width: 100%;
    border-collapse: collapse;
  }
  .file-table th {
    text-align: left;
    padding: 10px 14px;
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 1px;
    color: var(--text-dim);
    font-weight: 600;
    border-bottom: 1px solid var(--border);
    user-select: none;
  }
  .file-table td {
    padding: 10px 14px;
    font-size: 13px;
    border-bottom: 1px solid rgba(42,58,85,0.5);
    vertical-align: middle;
  }
  .file-table tr:hover td {
    background: var(--bg-hover);
  }
  .file-table tr { cursor: pointer; }

  .file-name {
    display: flex;
    align-items: center;
    gap: 10px;
    font-weight: 500;
  }
  .file-icon { font-size: 18px; flex-shrink: 0; }
  .file-size, .file-date {
    color: var(--text-secondary);
    font-family: 'JetBrains Mono', monospace;
    font-size: 12px;
  }
  .file-actions {
    display: flex;
    gap: 6px;
    opacity: 0;
    transition: opacity 0.2s;
  }
  tr:hover .file-actions { opacity: 1; }
  .file-actions .btn { padding: 4px 10px; font-size: 11px; }
  .file-check, #selectAll {
    width: 16px; height: 16px;
    cursor: pointer;
    accent-color: var(--accent);
  }

  /* ── MODALS ── */
  .modal-overlay {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0,0,0,0.7);
    z-index: 200;
    align-items: center;
    justify-content: center;
    backdrop-filter: blur(4px);
  }
  .modal-overlay.show { display: flex; }
  .modal {
    background: var(--bg-secondary);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 28px;
    min-width: 400px;
    max-width: 500px;
    box-shadow: 0 20px 60px rgba(0,0,0,0.5);
  }
  .modal h2 {
    font-size: 18px;
    margin-bottom: 16px;
    font-weight: 600;
  }
  .modal input[type="text"] {
    width: 100%;
    padding: 10px 14px;
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 8px;
    color: var(--text-primary);
    font-family: 'JetBrains Mono', monospace;
    font-size: 13px;
    margin-bottom: 16px;
  }
  .modal input:focus { outline: none; border-color: var(--accent); }
  select.modal-select {
    width: 100%;
    padding: 10px 14px;
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 8px;
    color: var(--text-primary);
    font-family: inherit;
    font-size: 14px;
  }
  select.modal-select option { background: var(--bg-secondary); color: var(--text-primary); }
  .modal label.fld { font-size: 13px; display: block; margin-bottom: 6px; color: var(--text-secondary); }
  .modal-buttons {
    display: flex;
    justify-content: flex-end;
    gap: 10px;
  }

  /* ── UPLOAD ZONE ── */
  .upload-zone {
    border: 2px dashed var(--border);
    border-radius: 12px;
    padding: 40px;
    text-align: center;
    color: var(--text-secondary);
    transition: all 0.3s;
    margin-bottom: 16px;
    cursor: pointer;
  }
  .upload-zone:hover, .upload-zone.dragover {
    border-color: var(--accent);
    background: rgba(59,130,246,0.05);
    color: var(--accent);
  }
  .upload-zone .icon { font-size: 40px; margin-bottom: 8px; }

  /* ── BROADCAST agent chips ── */
  .bc-chip {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 7px 12px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg-card);
    font-size: 13px;
    cursor: pointer;
    user-select: none;
    transition: border-color 0.15s, background 0.15s;
  }
  .bc-chip:hover { border-color: var(--accent); }
  .bc-chip:has(input:checked) { border-color: var(--accent); background: var(--bg-hover); }
  .bc-chip input { cursor: pointer; }

  /* ── LIVE VIEW / PC MONITOR ── */
  .pc-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
    gap: 12px;
  }
  /* จอกว้าง = 5 คอลัมน์ → 10 จอพอดี 2 แถวเต็มความกว้าง (ไม่เหลือที่ว่างข้างขวา)
     .pc-grid.single มี 2 class เลย specificity สูงกว่า ทับ media query ตอนซูมเครื่องเดียวได้เอง */
  @media (min-width: 1600px) { .pc-grid { grid-template-columns: repeat(5, 1fr); } }
  @media (min-width: 1150px) and (max-width: 1599px) { .pc-grid { grid-template-columns: repeat(4, 1fr); } }
  @media (min-width: 820px) and (max-width: 1149px) { .pc-grid { grid-template-columns: repeat(3, 1fr); } }
  /* ปุ่มเลือกหน้าบนแถบบน — จะได้ไม่ต้องเลื่อนลงไปกดข้างล่างตอนเครื่องเยอะ */
  .live-pages { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
  .live-page-btn { padding: 6px 11px; font-size: 12px; min-width: 34px; }
  .live-page-btn.active { border-color: var(--accent); background: var(--accent); color: #fff; font-weight: 700; }
  /* zoom เครื่องเดียว: จัดกึ่งกลาง + จำกัดความกว้าง ให้ภาพพอดีความสูงจอ ไม่ต้องเลื่อน */
  .pc-grid.single { grid-template-columns: 1fr; max-width: 1500px; margin: 0 auto; }
  .pc-grid.single .pc-shot { aspect-ratio: auto; height: calc(100vh - 240px); min-height: 300px; }
  .pc-tile {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 12px;
    overflow: hidden;
    cursor: pointer;
    transition: border-color .15s, transform .15s;
  }
  .pc-tile:hover { border-color: var(--accent); transform: translateY(-2px); }
  .pc-shot {
    position: relative;
    width: 100%;
    aspect-ratio: 16 / 9;
    background: #000;
    display: flex; align-items: center; justify-content: center;
  }
  .pc-shot img { width: 100%; height: 100%; object-fit: contain; display: none; }
  .pc-noimg { position: absolute; color: var(--text-dim); font-size: 13px; }
  .pc-tile-bar {
    display: flex; justify-content: space-between; align-items: center;
    padding: 9px 12px; font-size: 13px; font-weight: 600;
  }
  .pc-live-dot { font-size: 11px; font-weight: 500; color: var(--text-dim); }
  .pc-pager {
    display: flex; justify-content: center; align-items: center; gap: 14px;
    margin-top: 22px; color: var(--text-secondary); font-size: 13px;
  }
  .pc-pager .btn { padding: 6px 13px; }
  .pc-pager .btn:disabled { opacity: .4; cursor: default; }

  /* ── PROGRESS ── */
  .progress-bar {
    height: 4px;
    background: var(--bg-card);
    border-radius: 4px;
    overflow: hidden;
    margin: 8px 0;
  }
  .progress-fill {
    height: 100%;
    background: var(--accent);
    border-radius: 4px;
    transition: width 0.3s;
  }

  /* ── TOAST ── */
  .toast-container {
    position: fixed;
    bottom: 24px;
    right: 24px;
    z-index: 300;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .toast {
    padding: 12px 20px;
    border-radius: 10px;
    font-size: 13px;
    animation: slideIn 0.3s ease;
    display: flex;
    align-items: center;
    gap: 8px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.3);
  }
  .toast-success { background: rgba(34,197,94,0.15); border: 1px solid var(--success); color: var(--success); }
  .toast-error { background: rgba(239,68,68,0.15); border: 1px solid var(--danger); color: var(--danger); }
  .toast-info { background: rgba(59,130,246,0.15); border: 1px solid var(--accent); color: var(--accent); }
  @keyframes slideIn { from { transform: translateX(100px); opacity: 0; } }

  /* ── LOADING ── */
  .loading {
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 60px;
    color: var(--text-dim);
    gap: 12px;
  }
  .spinner {
    width: 20px; height: 20px;
    border: 2px solid var(--border);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  .empty-state {
    text-align: center;
    padding: 80px 20px;
    color: var(--text-dim);
  }
  .empty-state .icon { font-size: 60px; margin-bottom: 16px; }
  .empty-state h3 { font-size: 18px; margin-bottom: 8px; color: var(--text-secondary); }

  /* ── DASHBOARD ── */
  .stat-row {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 14px;
    margin-bottom: 26px;
  }
  .stat-tile {
    background: linear-gradient(140deg, var(--bg-card), var(--bg-secondary));
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 20px 22px;
    position: relative;
    overflow: hidden;
  }
  .stat-tile::before {
    content: '';
    position: absolute;
    top: 0; left: 0;
    width: 3px; height: 100%;
    background: var(--accent);
    opacity: 0.7;
  }
  .stat-label {
    font-size: 11px;
    color: var(--text-dim);
    margin-bottom: 10px;
    text-transform: uppercase;
    letter-spacing: 0.8px;
    font-weight: 600;
  }
  .stat-val { font-size: 32px; font-weight: 800; line-height: 1; letter-spacing: -0.5px; }

  .dash-search {
    padding: 9px 14px;
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 8px;
    color: var(--text-primary);
    font-family: inherit;
    font-size: 13px;
    min-width: 240px;
  }
  .dash-search:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
  .dash-search::placeholder { color: var(--text-dim); }

  .hero-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(135px, 1fr));
    gap: 9px;
  }
  .hero-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-height: 62px;
    position: relative;
    transition: transform 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
  }
  /* รูปตัวละครมุมขวาบน — combo หลายตัวจะซ้อนกันแบบไพ่ ไม่กินที่ */
  .hero-imgs { position: absolute; top: 7px; right: 8px; display: flex; pointer-events: none; }
  .hero-img {
    width: 25px; height: 25px; object-fit: cover; border-radius: 50%;
    border: 1px solid var(--border); background: var(--bg-secondary);
    box-shadow: 0 1px 4px rgba(0,0,0,.45);
    position: relative;      /* ให้ z-index ที่ตั้งจาก JS ทำงาน รูปซ้ายทับรูปขวา */
    flex: 0 0 auto;
  }
  .hero-card.with-img .hero-name { padding-right: 80px; }
  /* การ์ดที่กดดูรายละเอียดได้ */
  .hero-card.clickable { cursor: pointer; }
  .hero-card.clickable:active { transform: translateY(0) scale(0.985); }
  .hero-card.clickable::after {
    content: '›'; position: absolute; right: 9px; bottom: 5px;
    font-size: 15px; color: var(--text-dim); opacity: 0; transition: opacity .15s;
  }
  .hero-card.clickable:hover::after { opacity: 1; }

  /* การ์ดใหญ่ — ชื่อ combo ยาวๆ จะได้ไม่โดนตัดเหลือ "kappa+kukuru+..." */
  .hero-grid.big { grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 11px; }
  .hero-grid.big .hero-card { min-height: 86px; padding: 12px 14px; }
  /* การ์ดโฟลเดอร์ที่ติ๊กไว้ว่าจะโหลด */
  .hero-card.picked { border-color: var(--accent); background: rgba(59,130,246,0.10); }
  .hero-grid.big .hero-name { font-size: 13px; -webkit-line-clamp: 3; }
  .hero-grid.big .hero-count { font-size: 25px; }
  .hero-grid.big .hero-card.with-img .hero-name { padding-right: 82px; }
  @media (max-width: 620px) {
    .hero-grid.big { grid-template-columns: repeat(auto-fill, minmax(152px, 1fr)); gap: 8px; }
    .hero-grid.big .hero-count { font-size: 20px; }
  }

  /* ตัวแบ่งหน้าของ grid การ์ด */
  .grid-pager { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; margin: 0 0 10px; }
  .grid-pager .btn { padding: 5px 10px; font-size: 12px; min-width: 30px; }
  .grid-pager .btn.active { border-color: var(--accent); background: var(--accent); color: #fff; font-weight: 700; }
  .grid-pager .gp-info { font-size: 12px; color: var(--text-dim); margin-left: auto; }
  .hero-card:hover {
    border-color: var(--accent);
    transform: translateY(-2px);
    box-shadow: 0 6px 18px rgba(0,0,0,0.3);
  }
  .hero-name {
    font-size: 12px;
    font-weight: 500;
    color: var(--text-secondary);
    line-height: 1.3;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
    word-break: break-word;
  }
  .hero-count {
    font-size: 22px;
    font-weight: 800;
    color: var(--accent);
    line-height: 1;
    letter-spacing: -0.3px;
    margin-top: auto;
  }
  /* combo (หลายฮีโร่รวมกัน) ใช้สีส้มแยกจากฮีโร่เดี่ยว */
  .hero-card.combo { border-color: rgba(245,158,11,0.35); background: linear-gradient(140deg, var(--bg-card), rgba(245,158,11,0.05)); }
  .hero-card.combo .hero-count { color: var(--warning); }
  /* ชื่อหลัก (Line Ranger) — เน้นเขียวให้ต่างจากชื่ออื่นที่เจอในไฟล์ */
  .hero-card.main-name { border-color: rgba(16,185,129,0.4); background: linear-gradient(140deg, var(--bg-card), rgba(16,185,129,0.06)); }
  .hero-card.main-name .hero-count { color: var(--success); }
  .hero-sub { font-size: 10px; color: var(--text-dim); margin-top: 2px; }

  /* ── ตัวกรองชื่อตัว (ติ๊กเลือกจากชื่อที่เจอจริง) ── */
  .pick-panel {
    border: 1px solid var(--border); background: var(--bg-card);
    border-radius: 12px; padding: 12px 14px; margin-bottom: 18px;
  }
  .pick-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
  .pick-head .btn { padding: 5px 11px; font-size: 12px; }
  .pick-title { font-size: 13px; font-weight: 700; color: var(--text-secondary); margin-right: auto; }
  .pick-list { display: flex; flex-wrap: wrap; gap: 6px; max-height: 190px; overflow-y: auto; }
  .pick-chip {
    display: inline-flex; align-items: center; gap: 6px;
    border: 1px solid var(--border); background: var(--bg-secondary);
    border-radius: 20px; padding: 5px 11px; font-size: 12px; cursor: pointer;
    white-space: nowrap; user-select: none;
  }
  .pick-chip:hover { border-color: var(--accent); }
  .pick-chip.on { border-color: var(--success); background: rgba(16,185,129,0.12); color: var(--success); font-weight: 700; }
  .pick-chip .n { color: var(--text-dim); font-size: 11px; }
  .pick-chip.on .n { color: var(--success); }
  .pick-chip input { cursor: pointer; margin: 0; }
  /* ดาวตัวโปรด */
  .pick-chip .star { color: var(--text-dim); font-size: 13px; line-height: 1; cursor: pointer; }
  .pick-chip .star:hover { color: var(--warning); transform: scale(1.2); }
  .pick-chip.fav { border-color: rgba(245,158,11,.5); background: rgba(245,158,11,.10); }
  .pick-chip.fav .star { color: var(--warning); }
  /* ปุ่มสลับเงื่อนไข (ครบทุกตัว / ตัวใดก็ได้) */
  .seg { display: inline-flex; border-radius: 8px; overflow: hidden; border: 1px solid var(--border); }
  .seg .btn { border: none; border-radius: 0; padding: 5px 11px; font-size: 12px; }
  .seg .btn + .btn { border-left: 1px solid var(--border); }
  .seg .btn.on { background: var(--accent); color: #fff; font-weight: 700; }
  /* ช่องติ๊กเลือกชุดบนการ์ด */
  .set-tick { position: absolute; left: 9px; top: 9px; z-index: 2; cursor: pointer; }
  .set-tick input { cursor: pointer; width: 14px; height: 14px; }
  /* ดาวบนการ์ดชื่อตัว */
  .hero-card .fav-star { position: absolute; left: 8px; bottom: 6px; font-size: 12px; color: var(--warning); }

  /* ── MACHINE input-id cards (Dashboard input-id รายเครื่อง) ── */
  .machine-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(172px, 1fr));
    gap: 12px;
  }
  /* ── แผงความคืบหน้าตอนดึงข้อมูลจากเครื่องลูก (ใช้ร่วมกันทุก dashboard) ── */
  .dl-wrap {
    max-width: 720px; margin: 40px auto; padding: 26px 28px;
    background: linear-gradient(160deg, var(--bg-card), var(--bg-secondary));
    border: 1px solid var(--border); border-radius: 18px;
  }
  .dl-head { display: flex; align-items: center; gap: 10px; font-size: 13px; color: var(--text-secondary); }
  .dl-head .spinner { width: 16px; height: 16px; border-width: 2px; margin: 0; flex: none; }
  .dl-time { margin-left: auto; font-size: 12px; color: var(--text-dim); font-variant-numeric: tabular-nums; }
  .dl-big {
    text-align: center; margin: 16px 0 4px;
    font-size: 40px; font-weight: 800; letter-spacing: -1px; color: var(--text);
    font-variant-numeric: tabular-nums;
  }
  .dl-big span { color: var(--text-dim); font-weight: 600; font-size: 24px; }
  .dl-sub { text-align: center; font-size: 12px; color: var(--text-dim); margin-bottom: 16px; }
  .dl-track { height: 8px; border-radius: 999px; background: rgba(255,255,255,0.07); overflow: hidden; }
  .dl-bar {
    height: 100%; width: 0%; border-radius: 999px;
    background: linear-gradient(90deg, var(--accent), var(--success));
    transition: width 0.25s ease;
  }
  .dl-legend { display: flex; justify-content: center; gap: 16px; margin-top: 14px; font-size: 12px; }
  .dl-legend b { font-variant-numeric: tabular-nums; }
  .dl-dots { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 16px; justify-content: center; }
  .dl-dot {
    font-size: 11px; padding: 3px 9px; border-radius: 999px;
    border: 1px solid var(--border); color: var(--text-dim);
    background: rgba(255,255,255,0.03);
    transition: color 0.2s ease, border-color 0.2s ease, background 0.2s ease;
  }
  .dl-dot.ok { color: var(--success); border-color: rgba(52,211,153,0.45); background: rgba(52,211,153,0.10); }
  .dl-dot.err { color: var(--danger); border-color: rgba(248,113,113,0.45); background: rgba(248,113,113,0.10); }
  .dl-dot.wait { opacity: 0.55; }

  /* VPN: เครื่อง 30 กว่าเครื่องในตารางแถวละเครื่อง ยาวจนต้องเลื่อนทั้งหน้า
     เปลี่ยนเป็นการ์ดไหลไปทางขวา เต็มแถวแล้วขึ้นบรรทัดใหม่ */
  .wg-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(250px, 1fr));
    gap: 10px;
  }
  .wg-card {
    background: linear-gradient(150deg, var(--bg-card), var(--bg-secondary));
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 10px 12px;
    transition: border-color 0.15s ease, box-shadow 0.15s ease, background 0.15s ease;
    /* กดตรงไหนของการ์ดก็ติ๊กได้ ไม่ต้องเล็งช่องเล็กๆ · ลากข้ามการ์ดเพื่อติ๊กรวดได้ */
    cursor: pointer;
    user-select: none;
    -webkit-user-select: none;
  }
  .wg-card:hover { border-color: var(--accent); box-shadow: 0 6px 16px rgba(0,0,0,0.25); }
  .wg-card.on { border-color: rgba(96,165,250,0.55); background: linear-gradient(150deg, rgba(96,165,250,0.10), var(--bg-secondary)); }
  .wg-card.off { opacity: 0.45; }
  .wg-top { display: flex; align-items: center; gap: 8px; }
  /* ช่องติ๊กเป็นแค่ไอคอนบอกสถานะ — คลิกจริงรับที่ตัวการ์ด กันกดแล้วสลับสองรอบ */
  .wg-top input[type="checkbox"] {
    width: auto; margin: 0; flex: none; transform: scale(1.2); pointer-events: none;
  }
  .wg-nm {
    flex: 1; min-width: 0; font-size: 13px; font-weight: 600; color: var(--text);
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .wg-no {
    font-size: 11px; font-weight: 700; color: var(--accent);
    background: rgba(96,165,250,0.12); border-radius: 999px; padding: 1px 8px; flex: none;
  }
  .wg-st {
    margin-top: 6px; font-size: 11px; line-height: 1.45; color: var(--text-dim);
    word-break: break-word;
  }
  .mid-card {
    background: linear-gradient(150deg, var(--bg-card), var(--bg-secondary));
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 16px;
    text-align: center;
    transition: transform 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
  }
  .mid-card:hover { transform: translateY(-3px); border-color: var(--accent); box-shadow: 0 8px 20px rgba(0,0,0,0.28); }
  .mid-name {
    font-size: 13px; font-weight: 600; color: var(--text-secondary);
    margin-bottom: 10px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .mid-count {
    font-size: 38px; font-weight: 800; line-height: 1;
    font-family: 'JetBrains Mono', monospace; letter-spacing: -1px;
  }
  .mid-label { font-size: 11px; color: var(--text-dim); margin-top: 6px; }
  .mid-badge { display: inline-block; margin-top: 8px; padding: 2px 10px; border-radius: 20px; font-size: 11px; font-weight: 600; }
  .mid-badge.zero { background: rgba(239,68,68,0.15); color: var(--danger); }
  .mid-badge.low  { background: rgba(245,158,11,0.15); color: var(--warning); }

  /* ── MuMu control cards ── */
  .mumu-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(330px, 1fr)); gap: 14px; }
  .mumu-card { background: var(--bg-card); border: 1px solid var(--border); border-radius: 14px; padding: 16px; }
  .mumu-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
  .mumu-name { font-weight: 700; font-size: 14px; }
  .mumu-actions { display: flex; gap: 6px; flex-wrap: wrap; }
  .mumu-actions .btn { padding: 6px 10px; font-size: 12px; }
  .mumu-body { min-height: 30px; }
  /* หัวลิสต์จอ: บอกจำนวนจอ + ปุ่มเลือกทุกจอ */
  .mumu-inst-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 12px; color: var(--text-secondary); margin-bottom: 8px; }
  .mumu-selall { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; white-space: nowrap; }
  .mumu-selall input { width: auto; margin: 0; }
  /* ชิปจอแบบกระชับ ลงได้หลายอันต่อแถว + จำกัดความสูงให้การ์ดไม่ยาวเกินไป (จอเยอะเลื่อนดูได้) */
  .mumu-inst-wrap { display: flex; flex-wrap: wrap; gap: 6px; max-height: 208px; overflow-y: auto; padding-right: 2px; }
  .mumu-inst { display: inline-flex; align-items: center; gap: 5px; background: var(--bg-secondary); border: 1px solid var(--border); border-radius: 8px; padding: 5px 9px; font-size: 12px; cursor: pointer; }
  .mumu-inst input { width: auto; margin: 0; }
  .mumu-inst span { font-variant-numeric: tabular-nums; }
  /* แถบความคืบหน้าตอนสั่งงานทั้งฟลีต (เปิดทุกจอ ฯลฯ) */
  .mm-prog { background: var(--bg-card); border: 1px solid var(--border); border-radius: 12px; padding: 12px 16px; margin-bottom: 14px; }
  .mm-prog-top { display: flex; justify-content: space-between; align-items: center; gap: 10px; font-size: 13px; margin-bottom: 8px; }
  .mm-prog-track { height: 10px; background: var(--bg-secondary); border-radius: 6px; overflow: hidden; }
  .mm-prog-bar { height: 100%; width: 0%; background: var(--accent); border-radius: 6px; transition: width .25s ease; }

  /* ── COOKIE-RUN id cards (แสดงชื่อ id) ── */
  .id-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
    gap: 9px;
  }
  .id-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 11px 13px;
    display: flex;
    flex-direction: column;
    gap: 6px;
    min-height: 58px;
    transition: transform 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
  }
  .id-card:hover {
    border-color: var(--accent);
    transform: translateY(-2px);
    box-shadow: 0 6px 18px rgba(0,0,0,0.3);
  }
  .id-name-big {
    font-size: 14px;
    font-weight: 700;
    color: var(--text-primary);
    line-height: 1.35;
    word-break: break-all;
  }
  .id-machine {
    font-size: 11px;
    color: var(--text-dim);
    font-family: 'JetBrains Mono', monospace;
    margin-top: auto;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .id-badge {
    display: inline-block;
    font-size: 18px;
    font-weight: 800;
    color: var(--warning);
    background: rgba(245,158,11,0.15);
    border-radius: 8px;
    padding: 2px 10px;
    margin-left: 6px;
    vertical-align: middle;
    line-height: 1.2;
  }

  .agent-stats { display: flex; flex-direction: column; gap: 8px; }
  .agent-stat {
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 13px;
    padding: 12px 16px;
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 10px;
  }
  .pes-load-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(170px, 1fr));
    gap: 7px;
  }
  .pes-load-card {
    min-width: 0;
    padding: 8px 10px;
    align-items: flex-start;
    flex-direction: column;
    gap: 4px;
    font-size: 12px;
  }
  .pes-load-card > span {
    display: block;
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  /* ═══════════════ RESPONSIVE ═══════════════
     กติกา: หน้าเว็บห้ามเลื่อนซ้าย-ขวา อะไรที่กว้างเกิน (ตาราง/แถบปุ่ม/breadcrumb)
     ให้เลื่อนอยู่ในกล่องตัวเองแทน */
  html, body { max-width: 100%; overflow-x: hidden; }
  .content, .toolbar, .stat-row, .hero-grid, .machine-grid, .id-grid, .pc-grid, .mumu-grid { min-width: 0; }
  .toolbar > * { min-width: 0; }
  .file-table { width: 100%; }
  .table-scroll { overflow-x: auto; -webkit-overflow-scrolling: touch; }

  /* แถบปุ่มบนหัวเว็บ: ปุ่มเยอะ พอจอแคบให้ตัดบรรทัดแทนล้นออกนอกจอ */
  .header-actions { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; justify-content: flex-end; flex: 1 1 auto; }

  /* จอกลาง — บีบ sidebar ให้เนื้อหาได้ที่มากขึ้น */
  @media (max-width: 1400px) {
    .main-layout { grid-template-columns: 240px 1fr; }
    .header { padding: 14px 18px; }
    .content { padding: 18px; }
  }
  @media (max-width: 1150px) {
    .main-layout { grid-template-columns: 210px 1fr; }
    .header { flex-wrap: wrap; gap: 10px; }
    .header h1 { font-size: 18px; }
    .header-actions { gap: 8px; }
    .header-actions .btn { padding: 7px 11px; font-size: 12px; }
    .dash-search { min-width: 160px; flex: 1; }
    .stat-row { grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; }
    .stat-tile { padding: 15px 16px; }
    .stat-val { font-size: 26px; }
  }

  /* แท็บเล็ต — sidebar ย้ายขึ้นบนเป็นแถบแนวนอน */
  @media (max-width: 900px) {
    .main-layout { grid-template-columns: 1fr; min-height: auto; }
    .sidebar {
      border-right: none;
      border-bottom: 1px solid var(--border);
      padding: 12px;
      max-height: 46vh;
      overflow-y: auto;
    }
    /* การ์ดเครื่องอยู่ใน #agentList — ต้องทำ flex ที่ตัวนี้ ไม่ใช่ที่ .sidebar
       ไม่งั้น .sidebar มีลูกแค่ตัวเดียว การ์ดเลยเรียงลงล่างเป็นคอลัมน์เดียวเหลือที่ว่างข้างขวา */
    #agentList { display: flex; flex-wrap: wrap; gap: 8px; align-content: flex-start; }
    .sidebar-title { display: none; }
    .agent-card { min-width: 150px; flex: 1 1 190px; max-width: 320px; margin-bottom: 0; padding: 10px 12px; }
    .agent-card h3 { font-size: 13px; }
    .agent-card .meta { font-size: 10px; }
    /* ตัวแบ่งหน้าต้องกินเต็มบรรทัด ไม่งั้นโดนบีบอยู่ข้างการ์ด */
    .agent-pager { width: 100%; flex: 1 0 100%; margin-bottom: 4px; padding-bottom: 8px; }
    .no-agents { flex: 1 0 100%; }
    /* ซูมเครื่องเดียวใน Live View — เผื่อความสูงให้พอดีจอเตี้ย */
    .pc-grid.single .pc-shot { height: calc(100vh - 300px); min-height: 220px; }
  }

  /* มือถือ */
  @media (max-width: 620px) {
    .header { padding: 12px 14px; }
    .header h1 { font-size: 16px; gap: 6px; }
    .header h1 .icon { font-size: 20px; }
    .header-actions { width: 100%; justify-content: flex-start; }
    .header-actions .btn { padding: 7px 10px; font-size: 11px; }
    .content { padding: 14px 12px; }
    .sidebar { max-height: 40vh; }
    .agent-card { min-width: 0; flex: 1 1 145px; max-width: none; }

    .toolbar { gap: 8px; }
    .toolbar h2 { font-size: 16px !important; width: 100%; }
    .toolbar .btn, .toolbar .project-select { flex: 1 1 auto; justify-content: center; }
    .dash-search { min-width: 0; width: 100%; flex: 1 0 100%; }
    .breadcrumb { flex: 1 0 100%; font-size: 12px; padding: 7px 10px; }
    .select-n { flex: 1 1 100%; }
    .select-n input { flex: 1; width: auto; }

    .stat-row { grid-template-columns: repeat(2, 1fr); gap: 8px; margin-bottom: 18px; }
    .stat-tile { padding: 12px 13px; border-radius: 12px; }
    .stat-label { font-size: 10px; }
    .stat-val { font-size: 21px; }

    .hero-grid { grid-template-columns: repeat(auto-fill, minmax(112px, 1fr)); gap: 7px; }
    .hero-count { font-size: 18px; }
    .machine-grid { grid-template-columns: repeat(auto-fill, minmax(132px, 1fr)); gap: 8px; }
    .wg-grid { grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: 8px; }
    .mid-count { font-size: 28px; }
    .id-grid { grid-template-columns: repeat(auto-fill, minmax(148px, 1fr)); }
    .mumu-grid { grid-template-columns: 1fr; }
    .pc-grid { grid-template-columns: 1fr; }
    .pc-grid.single .pc-shot { height: auto; aspect-ratio: 16/9; min-height: 0; }

    /* ตารางไฟล์: ซ่อนคอลัมน์รอง เหลือ ชื่อ + ปุ่ม ให้อ่านง่ายบนจอแคบ */
    .file-table th:nth-child(3), .file-table td:nth-child(3),
    .file-table th:nth-child(4), .file-table td:nth-child(4) { display: none; }
    .file-table th, .file-table td { padding: 9px 8px; font-size: 12px; }
    .file-table th:nth-child(2) { width: auto; }
    .file-name { word-break: break-word; }
    .file-actions .btn { padding: 4px 7px; }

    /* แถวสรุปรายเครื่อง: ชื่อกับตัวเลขคนละบรรทัด ไม่เบียดกัน */
    .agent-stat { flex-direction: column; align-items: flex-start; gap: 5px; padding: 10px 12px; font-size: 12px; }

    .modal { min-width: 0; width: 100%; padding: 20px 18px; border-radius: 14px; }
    .modal-buttons { flex-wrap: wrap; }
    .modal-buttons .btn { flex: 1 1 auto; justify-content: center; }
    .upload-zone { padding: 26px 16px; }
    .upload-zone .icon { font-size: 32px; }
    .toast-container { left: 12px; right: 12px; bottom: 12px; }
    .toast { width: auto; }
  }

  /* modal ต้องไม่ล้นจอเตี้ย/แคบ ไม่ว่าจะ breakpoint ไหน */
  .modal-overlay { padding: 16px; }
  .modal { max-height: calc(100vh - 32px); overflow-y: auto; }

  /* จอสัมผัสไม่มี hover — ปุ่มที่ซ่อนรอ hover จะกดไม่ได้เลย ต้องโชว์ค้างไว้ */
  @media (hover: none), (pointer: coarse), (max-width: 620px) {
    .file-actions { opacity: 1; }
    .agent-card .power-btn { opacity: 1; }
  }
</style>
</head>
<body>

<!-- HEADER -->
<div class="header">
  <h1>
    <span class="icon">📁</span>
    Remote File Manager
    <span style="font-size:11px; font-weight:400; color:var(--text-dim); margin-left:10px" title="เวลาที่โค้ด server ถูกอัปเดตล่าสุด — ใช้เช็กว่า deploy โค้ดใหม่สำเร็จหรือยัง">build __APP_BUILD__</span>
  </h1>
  <div class="header-actions">
    <button class="btn" onclick="openDashboard()">⚽ Dashboard PES</button>
    <button class="btn" onclick="openBackupDashboard()">🗄️ Dashboard Backup</button>
    <button class="btn" onclick="openInputIdDashboard()">📥 input-id รายเครื่อง</button>
    <button class="btn" onclick="openRangerInputDashboard()" title="ไฟล์ .xml ใน main/input-id ของ Line Ranger รายเครื่อง + โหลด/แบ่งได้">📥 input-id (Line Ranger)</button>
    <button class="btn" onclick="openCookieDashboard()">🍪 Dashboard Cookie-Run</button>
    <button class="btn" onclick="openRangerDashboard()">🏹 Dashboard Line Ranger</button>
    <button class="btn" onclick="openRangerFindDashboard()">🔎 Line Ranger-Find</button>
    <button class="btn" onclick="openSevenDayDashboard()" title="นับไฟล์ในโฟลเดอร์ 7day-check ตามแบบ [7=7], [7=4] ... รายเครื่อง">📅 เช็ค 7 วัน</button>
    <button class="btn" onclick="openCoinDashboard()" title="ไฟล์ .dat ใน pes/check-coin แยกตามเลข [900] ... รายเครื่อง + โหลด .zip">🪙 check-coin</button>
    <button class="btn" onclick="openLoginSuccessDashboard()" title="ไฟล์ใน main/login-success รายเครื่อง + โหลด/ย้ายออกมาทั้งหมด">✅ login-success</button>
    <button class="btn" onclick="openFastRandomDashboard()">🎲 fast-random</button>
    <button class="btn" onclick="openPlayDashboard()" title="ไฟล์ .xml ใน main\\play-stage30-100-150 ของ Line Ranger แยกตามเลข stage (30/100/150) + โหลด .zip">🎮 play-stage</button>
    <button class="btn" onclick="openNoHeroDashboard()" title="ไฟล์ใน pes/no-hero รายเครื่อง + โหลด/ย้ายออกมาทั้งหมด">🚫 no-hero</button>
    <button class="btn" onclick="openBottiketDashboard()">🎫 Dashboard bot-tiket</button>
    <button class="btn" onclick="openBroadcastInput()">📤 ส่งเข้า input-id (ทุกเครื่อง)</button>
    <button class="btn" onclick="openBroadcastBackup()">💾 ส่งเข้า backup (ทุกเครื่อง)</button>
    <button class="btn" onclick="openBroadcastBottiket()">🎫 ส่งเข้า bot-tiket (ทุกเครื่อง)</button>
    <button class="btn" onclick="openMumuDashboard()">🎮 MuMu</button>
    <button class="btn" onclick="openWgDashboard()" title="VPN แยกจอ (WireGuard) ของบอท LGR - ลบ/สร้างไฟล์ใหม่แล้วส่งให้แต่ละเครื่อง">🔐 VPN</button>
    <button class="btn" onclick="openProxyDashboard()" title="แจกจ่าย proxy.txt ลง LGR\main ของแต่ละเครื่องจาก proxy_split (แปลงเป็น proxy.txt อัตโนมัติ ห้ามซ้ำกัน)">🌐 Proxy (LGR)</button>
    <button class="btn" onclick="quickArrangeAll()" title="เรียงหน้าต่าง MuMu ทุกเครื่อง — ค่าเริ่มต้นใช้ปุ่ม Arrange ของ MuMu เอง (เปลี่ยนเป็นตารางเองได้ในหน้า MuMu)">🔲 เรียงจอ</button>
    <button class="btn" onclick="quickMinimizeAll()" title="ย่อทุกหน้าต่างลง taskbar ทุกเครื่อง + ปิดหน้าต่าง Cloudflare WARP ลง tray (ไม่ตัด VPN)">🗕 พับทุกแอป</button>
    <button class="btn" onclick="openMumuCloneDashboard()">🧬 Clone MuMu</button>
    <button class="btn" onclick="openRunFileDashboard()">▶️ รันไฟล์ .bat/.exe</button>
    <button class="btn" onclick="openOneClickDashboard()" title="หยุดบอท → ปิด MuMu → เปิด MuMu ทุกจอ → รอบูต → รัน .bat — ทุกเครื่องที่ติ๊ก พร้อมกัน">🚀 One-click</button>
    <button class="btn" onclick="openBotUpdateDashboard()">⬆️ อัปเดตบอท (ติ๊กเลือกเครื่อง)</button>
    <button class="btn" onclick="openBotUpdateDashboard('lgr')" title="ดึงโค้ด Line Ranger ตัวล่าสุดจาก GitHub (leokungYT/main) มาทับโฟลเดอร์ main ของเครื่องที่ติ๊ก">🏹 อัปเดต LGR (ติ๊กเลือกเครื่อง)</button>
    <button class="btn" style="background:#e67e22" onclick="fixAllAgents()" title="คลิกเดียวจบ: ยิง FIX-ALL.bat (pull code + restart swap_bot + flush DNS + restart agent) ไปทุกเครื่อง online พร้อมกัน">🔧 Fix-All ทุกเครื่อง</button>
    <button class="btn" onclick="openLiveView()">🖥️ Live View</button>
    <span class="status-badge status-online" id="connStatus">● เชื่อมต่อแล้ว</span>
  </div>
</div>

<!-- MAIN LAYOUT -->
<div class="main-layout">
  <!-- SIDEBAR -->
  <div class="sidebar">
    <div class="sidebar-title">เครื่องลูก (Agents)</div>
    <div id="agentList">
      <div class="no-agents">
        ⏳<br>รอเครื่องลูกเชื่อมต่อ...<br>
        <small>เปิด agent.py ที่เครื่องลูก</small>
      </div>
    </div>
  </div>

  <!-- CONTENT -->
  <div class="content" id="contentArea">
    <div class="empty-state">
      <div class="icon">🖥️</div>
      <h3>เลือกเครื่องลูกเพื่อเริ่มต้น</h3>
      <p>เลือกเครื่องลูกจากแถบด้านซ้ายเพื่อดูไฟล์</p>
    </div>
  </div>
</div>

<!-- RANGER DETAIL MODAL (กดการ์ดแล้วดูข้อมูลเต็ม) -->
<div class="modal-overlay" id="rfDetailModal" onclick="if(event.target===this)closeModal('rfDetailModal')">
  <div class="modal" style="min-width:min(560px,100%); max-width:640px">
    <div id="rfDetailBody"></div>
    <div class="modal-buttons" style="margin-top:16px">
      <button class="btn btn-primary" onclick="closeModal('rfDetailModal')">ปิด</button>
    </div>
  </div>
</div>

<!-- RENAME MODAL -->
<div class="modal-overlay" id="renameModal">
  <div class="modal">
    <h2>✏️ เปลี่ยนชื่อ</h2>
    <input type="text" id="renameInput" placeholder="ชื่อใหม่...">
    <div class="modal-buttons">
      <button class="btn" onclick="closeModal('renameModal')">ยกเลิก</button>
      <button class="btn btn-primary" onclick="confirmRename()">บันทึก</button>
    </div>
  </div>
</div>

<!-- UPLOAD MODAL -->
<div class="modal-overlay" id="uploadModal">
  <div class="modal">
    <h2>📤 อัปโหลดไฟล์ไปเครื่องลูก</h2>
    <div class="upload-zone" id="uploadZone" onclick="document.getElementById('fileInput').click()">
      <div class="icon">📎</div>
      <div>คลิกเลือกไฟล์ หรือลากไฟล์มาวาง</div>
      <small>ขนาดไม่เกิน __MAX_UPLOAD_MB__MB</small>
    </div>
    <input type="file" id="fileInput" style="display:none" multiple>
    <div id="uploadList"></div>
    <div class="modal-buttons">
      <button class="btn" onclick="closeModal('uploadModal')">ปิด</button>
    </div>
  </div>
</div>

<!-- TRANSFER MODAL (ย้าย/คัดลอกไฟล์ ข้ามเครื่อง) -->
<div class="modal-overlay" id="transferModal">
  <div class="modal" style="min-width:480px; max-width:580px">
    <h2>📦 ย้าย / คัดลอกไฟล์ไปเครื่องอื่น</h2>
    <div id="transferSummary" style="font-size:13px; color:var(--text-secondary); margin-bottom:14px"></div>

    <label class="fld">ปลายทาง — เครื่องที่จะรับไฟล์</label>
    <select id="transferDest" class="modal-select" style="margin-bottom:14px"></select>

    <div style="display:flex; gap:10px; margin-bottom:6px">
      <div style="flex:1">
        <label class="fld">โปรเจกต์ (โฟลเดอร์หลัก)</label>
        <input type="text" id="transferBase" placeholder="เช่น pes">
      </div>
      <div style="flex:1">
        <label class="fld">โฟลเดอร์ย่อย</label>
        <input type="text" id="transferSub" placeholder="เช่น input-id">
      </div>
    </div>
    <div style="font-size:11px; color:var(--text-dim); margin-bottom:14px">
      ไฟล์จะไปอยู่ที่โฟลเดอร์เดียวกันของเครื่องปลายทาง (เครื่องปลายทาง resolve พาธเอง — ต้องมีโฟลเดอร์นี้ใน allowed_paths)
    </div>

    <label style="display:flex; align-items:center; gap:8px; font-size:13px; margin-bottom:6px; cursor:pointer">
      <input type="checkbox" id="transferDelete" checked style="width:auto"
             onchange="document.getElementById('transferStartBtn').textContent = this.checked ? '🚀 เริ่มย้าย' : '📋 เริ่มคัดลอก'">
      ลบไฟล์ต้นทางหลังส่งสำเร็จ (ติ๊ก = ย้าย, ไม่ติ๊ก = คัดลอก)
    </label>

    <div id="transferStatus" style="display:none; margin:12px 0">
      <div style="display:flex; justify-content:space-between; align-items:center; font-size:13px; margin-bottom:6px">
        <span id="txStatusText" style="font-weight:700; color:var(--accent)">กำลังเตรียม...</span>
        <span id="txStatusCount" style="font-size:12px"></span>
      </div>
      <div class="progress-bar" style="height:10px"><div id="txStatusBar" class="progress-fill" style="width:0%"></div></div>
      <div id="txStatusCur" style="font-size:11px; color:var(--text-dim); margin-top:5px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis"></div>
    </div>

    <div id="transferProgress" style="max-height:160px; overflow-y:auto; margin:8px 0; font-size:12px; line-height:1.6"></div>

    <div class="modal-buttons">
      <button class="btn" id="transferCloseBtn" onclick="transferCloseOrCancel()">ปิด</button>
      <button class="btn btn-primary" id="transferStartBtn" onclick="startTransfer()">🚀 เริ่มย้าย</button>
    </div>
  </div>
</div>

<!-- TOAST CONTAINER -->
<div class="toast-container" id="toasts"></div>

<script>
// ═══════════════════════════════════════════════════════════
//  STATE
// ═══════════════════════════════════════════════════════════
let socket = null;
let currentAgent = null;
let currentPath = '';
let currentFiles = [];
let renameTarget = null;
let agentsData = [];

// ═══════════════════════════════════════════════════════════
//  DASHBOARD (นับ found-hero รวมทุกเครื่อง)
// ═══════════════════════════════════════════════════════════
const HERO_LIST = ["Fabio Cannavaro","Paolo Maldini","Daniele De Rossi","Didier Drogba","Mohamed Salah","Nico Paz","Federico Dimarco","Luka","rgson","Arribas","Aubameyang","Ramedhan Saifullah","Chrigor","Lamine=x2","Mbappe","Joan Garcia","Martin Odegaard","Atep","Gareth Bale","Marcelo","Peter Schmeichel","Leonardo Bonucci","Ronald Koeman","Casemiro","Erling Haaland","Hugo Ekitike","Declan Rice","Hidetoshi Nakata","Seigo Narazaki","Shunsuke Nakamura","Vitinha","David Raya","Kvaratskhelia","Johan Cruyff","Filippo Inzaghi","Jordi Alba","Oliver Kahn","David Beckham","Rivaldo","Gianluigi Buffon","Andrea Pirlo","Gialuca Zambrotta","Lilian Thuram","Patrick Vieira","Marcel Desailly","Luis Suarez","Schweinsteiger","Bronckhorst"];

let cookieScope = 'ALL';     // scope แยกของ dashboard cookie-run

function pcSelectHtml(scopeVal, onchangeExpr) {
  const agents = agentsData || [];
  let opts = `<option value="ALL"${scopeVal === 'ALL' ? ' selected' : ''}>🖥️ รวมทุกเครื่อง</option>`;
  opts += agents.map(a => `<option value="${escHtml(a.agent_id)}"${scopeVal === a.agent_id ? ' selected' : ''}>🖥️ ${escHtml(a.name || a.hostname || a.agent_id)}</option>`).join('');
  return `<select class="btn project-select" onchange="${onchangeExpr}" title="เลือกเครื่องที่จะแสดง">${opts}</select>`;
}

function countHeroesOnAgent(agentId, subpath) {
  // ยังโยน error ให้ผู้เรียกเดิมจับได้เหมือนเดิม (หน้า PES ใช้ try/catch ดักอยู่)
  return rpc(agentId, 'request_count_heroes',
             { names: HERO_LIST, subpath: subpath || 'found-hero', base_match: 'pes' }, 90000)
    .then(r => { if (r && r.error) throw new Error(r.error); return r; });
}

// นับไฟล์ที่เหลือในโฟลเดอร์ pes/input-id ของเครื่องนั้น (ไม่ throw — คืน object เสมอ)
function countInputIdOnAgent(agentId) {
  return countPesFolderOnAgent(agentId, 'input-id');
}

function countPesFolderOnAgent(agentId, subpath) {
  const agent = (agentsData || []).find(a => a.agent_id === agentId);
  const payload = { subpath: subpath, base_match: 'pes' };
  if (agent && (agent.caps || []).includes('count_folder_summary')) {
    return rpc(agentId, 'request_count_folder', payload, 90000);
  }
  return rpc(agentId, 'request_list_ids', payload, 90000);
}

// dashboard แบบนับไฟล์ตามชื่อฮีโร่ — ใช้ทั้ง PES (found-hero) และ Backup (backup) โครงเดียวกัน ต่างแค่โฟลเดอร์
const DASH_KINDS = {
  hero:   { subpath: 'found-hero', label: 'found-hero', title: '⚽ Dashboard PES', reopen: 'openDashboard' },
};
let _dashScope = { hero: 'ALL' };
let _heroDashRunId = 0;

function openDashboard() { return openHeroDash('hero'); }

// เลขนำหน้าชื่อฮีโร่อย่าง "[70]-Mbappe-w" เป็นแค่ป้ายกำกับ ไม่ใช่ชื่อคนละตัว
// ตัดทิ้งแล้วยุบเข้าการ์ด "Mbappe-w" อันเดียว (agent รุ่นใหม่ตัดให้ตั้งแต่ต้นทางแล้ว
// แต่เครื่องที่ยัง agent เก่าส่งชื่อเต็มมา เลยต้องตัดซ้ำที่นี่ด้วย)
const HERO_TAG_RE = /^\[\s*\d+\s*\]\s*[-_]?\s*/;
function stripHeroTag(name) {
  return String(name).split('+').map(x => x.trim().replace(HERO_TAG_RE, '').trim())
    .filter(Boolean).join('+') || String(name);
}
// รวม {combo: จำนวน} เข้า dst โดยตัดเลขนำหน้าก่อน (ชื่อที่ซ้ำกันหลังตัดจะบวกกัน)
function mergeCombos(dst, src) {
  for (const k in (src || {})) {
    const nk = stripHeroTag(k);
    dst[nk] = (dst[nk] || 0) + src[k];
  }
  return dst;
}

async function openHeroDash(kind) {
  const runId = ++_heroDashRunId;
  const cfg = DASH_KINDS[kind];
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const allAgents = agentsData || [];
  if (_dashScope[kind] !== 'ALL' && !allAgents.some(a => a.agent_id === _dashScope[kind])) _dashScope[kind] = 'ALL';
  const agents = _dashScope[kind] === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === _dashScope[kind]);

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">${cfg.title} — ${cfg.label}</h2>
      ${pcSelectHtml(_dashScope[kind], `_dashScope['${kind}']=this.value; ${cfg.reopen}()`)}
      <button class="btn btn-primary" onclick="${cfg.reopen}()">🔄 รีเฟรช</button>
    </div>
    <div class="loading"><div class="spinner"></div>กำลังดึงข้อมูลจาก ${agents.length} เครื่อง...</div>
    <h3 style="margin:16px 0 10px; font-size:14px; color:var(--text-secondary)">สถานะโหลดรายเครื่อง</h3>
    <div class="agent-stats" id="pesLoadStatusList">${agents.map((a, i) => `
      <div class="agent-stat"><span>🖥️ ${escHtml(a.name || a.hostname || a.agent_id)}</span>
      <span id="pesLoadStatus_${runId}_${i}" style="color:var(--accent)">กำลังโหลด...</span></div>`).join('')}</div>`;

  if (!allAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }

  const comboTotals = {};
  const folderTotals = {};
  const pesGroupCombos = {}, pesPerAgent = [];
  let grandTotal = 0, onlineCount = 0, matchedTotal = 0;
  const perAgent = new Array(agents.length);
  const loadStates = agents.map(a => ({
    name: a.name || a.hostname || a.agent_id,
    state: 'loading',
    text: 'กำลังโหลด...',
  }));
  let noHeroTotal = 0;
  const renderProgress = () => {
    if (runId !== _heroDashRunId) return;
    _pesCache = { groupCombos: pesGroupCombos, groupFiles: folderTotals, perAgent: pesPerAgent };
    renderHeroDash(kind, comboTotals, grandTotal, perAgent.filter(Boolean), agents.length,
                   onlineCount, folderTotals, matchedTotal, noHeroTotal, loadStates);
  };
  renderProgress();

  // ส่งคำขอพร้อมกันและแสดงผลของแต่ละเครื่องทันทีที่เครื่องนั้นตอบ ไม่รอเครื่องที่ช้าที่สุด
  await Promise.all(agents.map(async (a, ai) => {
    try {
      const [res, ir, nr] = await Promise.all([
        countHeroesOnAgent(a.agent_id, cfg.subpath),
        countInputIdOnAgent(a.agent_id),
        countPesFolderOnAgent(a.agent_id, 'no-hero'),
      ]);
      const errors = [res, ir, nr].filter(r => r && r.error).map(r => r.error);
      loadStates[ai].state = errors.length ? (errors.length === 3 ? 'error' : 'warning') : 'success';
      loadStates[ai].text = errors.length
        ? `${errors.length === 3 ? 'โหลดไม่สำเร็จ' : 'โหลดบางส่วน'}: ${errors.join(' / ')}`
        : 'โหลดสำเร็จ';
      onlineCount++;
      grandTotal += res.total_files || 0;
      const noHeroCount = nr && !nr.error && typeof nr.total === 'number' ? nr.total : null;
      if (noHeroCount != null) noHeroTotal += noHeroCount;
      perAgent[ai] = {
        name: a.name || a.hostname || a.agent_id,
        total: res.total_files || 0, exists: res.exists,
        inputId: (ir && typeof ir.total === 'number') ? ir.total : null,
        inputExists: ir ? ir.exists : undefined,
        noHeroCount,
        loadWarning: errors.join(' / '),
      };
      mergeCombos(comboTotals, res.combos);
      // แยกตามโฟลเดอร์ย่อย (hero1 / hero2 / ...) เอาไว้โชว์ว่าไฟล์อยู่โฟลเดอร์ไหน
      const gt = res.group_totals || {};
      for (const g in gt) folderTotals[g] = (folderTotals[g] || 0) + gt[g];
      matchedTotal += res.matched_files || 0;
      // เก็บไว้ให้หน้ารายละเอียด (กดการ์ด) ใช้ — โครงเดียวกับหน้า Line Ranger
      const gcRaw = res.groups || {};
      const gc = {};
      for (const g in gcRaw) {
        gc[g] = mergeCombos({}, gcRaw[g]);                       // ตัดเลขนำหน้าในชั้นโฟลเดอร์ด้วย
        mergeCombos(pesGroupCombos[g] || (pesGroupCombos[g] = {}), gcRaw[g]);
      }
      pesPerAgent[ai] = { name: a.name || a.hostname || a.agent_id, byGroup: gc };
    } catch (e) {
      const message = String(e.message || e);
      loadStates[ai].state = 'error';
      loadStates[ai].text = `โหลดไม่สำเร็จ: ${message}`;
      perAgent[ai] = { name: a.name || a.hostname || a.agent_id, error: message };
    }
    renderProgress();
  }));
}

function filterHeroCards(q) {
  q = (q || '').trim().toLowerCase();
  let shown = 0;
  document.querySelectorAll('.hero-card, .id-card').forEach(card => {
    const match = !q || (card.dataset.name || '').toLowerCase().includes(q);
    card.style.display = match ? '' : 'none';
    if (match) shown++;
  });
  const noRes = document.getElementById('dashNoResult');
  if (noRes) noRes.style.display = shown === 0 ? '' : 'none';
}

function renderHeroDash(kind, comboTotals, grandTotal, perAgent, totalMachines, onlineCount, folderTotals, matchedTotal, noHeroTotal, loadStates = []) {
  const cfg = DASH_KINDS[kind];
  const content = document.getElementById('contentArea');
  const sorted = Object.keys(comboTotals)
    .map(k => ({ name: k, count: comboTotals[k] }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));
  const cards = sorted.length ? sorted.map(h => `
    <div class="hero-card clickable${h.name.includes('+') ? ' combo' : ''}" data-name="${escHtml(h.name)}"
         onclick="rfOpenDetail('combo', '${escAttr(h.name)}', 'pes')" title="กดดูข้อมูลเต็ม + โหลดไฟล์">
      <div class="hero-name" title="${escHtml(h.name)}">${escHtml(h.name)}</div>
      <div class="hero-count">${h.count}</div>
    </div>`).join('') : '<div class="empty-state" style="grid-column:1/-1"><div class="icon">📭</div><h3>ไม่พบไฟล์ที่ตรงกับชื่อฮีโร่</h3></div>';

  // รวมรายชื่อ — ชื่อเดียวกันที่อยู่คนละ combo บวกกัน (เหมือนหน้า Line Ranger)
  const nameTotals = {}, nameCombos = {};
  sorted.forEach(c => c.name.split('+').map(s => s.trim()).filter(Boolean).forEach(n => {
    nameTotals[n] = (nameTotals[n] || 0) + c.count;
    nameCombos[n] = (nameCombos[n] || 0) + 1;
  }));
  const nameList = Object.keys(nameTotals)
    .map(n => ({ name: n, count: nameTotals[n], combos: nameCombos[n] }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));
  const nameCards = nameList.length ? nameList.map(n => `
    <div class="hero-card clickable main-name" data-name="${escHtml(n.name)}"
         onclick="rfOpenDetail('name', '${escAttr(n.name)}', 'pes')" title="กดดูข้อมูลเต็ม + โหลดไฟล์">
      <div class="hero-name" title="${escHtml(n.name)}">${escHtml(n.name)}</div>
      <div class="hero-count">${n.count.toLocaleString()}</div>
      <div class="hero-sub">${n.combos} แบบ</div>
    </div>`).join('') : '';

  // แยกตามโฟลเดอร์ย่อยใน found-hero (hero1 / hero2 / ...)
  const fT = folderTotals || {};
  const folderKeys = Object.keys(fT).sort((a, b) => (fT[b] - fT[a]) || a.localeCompare(b));
  // การ์ดโฟลเดอร์ (hero1/hero2/…) ติ๊กเลือกได้ แล้วโหลดเฉพาะที่ติ๊ก — เหมือนหน้า Line Ranger-Find
  _pesFolders = folderKeys.filter(g => g);        // ชื่อโฟลเดอร์จริง (ตัดชั้นนอกออก)
  _pesFolderFiles = {};
  folderKeys.forEach(g => { _pesFolderFiles[g] = fT[g] || 0; });
  if (!_pesPickTouched) _pesFolders.forEach(g => _pesPick.add(g));   // เลือกโฟลเดอร์ใหม่ที่ทยอยโหลดเข้ามาจนกว่าผู้ใช้เลือกเอง
  const folderCards = folderKeys.map(g => {
    const nm = g || 'ชั้นนอก';
    const on = !g || _pesPick.has(g);
    return `
    <div class="hero-card ${on ? 'picked' : ''}" id="pesFold_${escAttr(nm)}" data-name="${escHtml(nm)}"
         ${g ? `onclick="pesTogglePick('${escAttr(g)}')" style="cursor:pointer"` : ''}>
      <div class="hero-name">${g ? `<input type="checkbox" ${on ? 'checked' : ''} onclick="event.stopPropagation(); pesTogglePick('${escAttr(g)}')" style="width:auto; margin:0 6px 0 0; vertical-align:middle">` : ''}📁 ${escHtml(nm)}</div>
      <div class="hero-count">${fT[g].toLocaleString()}</div>
      <div class="hero-sub">ไฟล์</div>
    </div>`;
  }).join('');
  const inputIdTotal = perAgent.reduce((s, p) => s + (p.inputId || 0), 0);
  const agentRows = perAgent.map(p => {
    let right;
    if (p.error) {
      right = '<span style="color:var(--danger)">' + escHtml(p.error) + '</span>';
    } else {
      const inputTxt = p.inputExists === false
        ? '<span style="color:var(--warning)">ไม่พบ input-id</span>'
        : (p.inputId == null ? '<span style="color:var(--text-dim)">-</span>'
                             : '<b style="color:var(--accent)">' + p.inputId + '</b> ไฟล์');
      const folderTxt = p.exists === false
        ? '<span style="color:var(--warning)">ไม่พบ ' + cfg.label + '</span>'
        : (p.total + ' ไฟล์');
      right = '<span title="ไฟล์ที่เหลือในโฟลเดอร์ input-id">📥 input-id: ' + inputTxt + '</span>'
            + '<span style="color:var(--text-dim); margin:0 10px">·</span>'
        + '<span style="color:var(--text-secondary)" title="ไฟล์ในโฟลเดอร์ ' + cfg.label + '">🗂️ ' + cfg.label + ': ' + folderTxt + '</span>'
        + '<span style="color:var(--text-dim); margin:0 10px">·</span>'
        + '<span title="ไฟล์ใน pes/no-hero">🚫 no-hero: '
        + (p.noHeroCount == null ? '<span style="color:var(--text-dim)">-</span>'
                 : '<b style="color:var(--warning)">' + p.noHeroCount.toLocaleString() + '</b> ไฟล์')
        + '</span>';
      if (p.loadWarning) right += '<span style="color:var(--warning); margin-left:10px" title="' + escHtml(p.loadWarning) + '">⚠️ โหลดบางส่วน</span>';
    }
    return '<div class="agent-stat"><span>🖥️ ' + escHtml(p.name) + '</span><span>' + right + '</span></div>';
  }).join('');
  const loadDone = loadStates.filter(s => s.state !== 'loading').length;
  const loadStatusRows = loadStates.map(s => {
    const color = s.state === 'success' ? 'var(--success)'
      : s.state === 'error' ? 'var(--danger)'
      : s.state === 'warning' ? 'var(--warning)' : 'var(--accent)';
    return `<div class="agent-stat pes-load-card"><span title="${escHtml(s.name)}">🖥️ ${escHtml(s.name)}</span><span title="${escHtml(s.text)}" style="color:${color}">${escHtml(s.text)}</span></div>`;
  }).join('');

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">${cfg.title}</h2>
      ${pcSelectHtml(_dashScope[kind], `_dashScope['${kind}']=this.value; ${cfg.reopen}()`)}
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาชื่อฮีโร่ / combo..." oninput="filterHeroCards(this.value)">
      <button class="btn btn-primary" onclick="${cfg.reopen}()">🔄 รีเฟรช</button>
    </div>
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องทั้งหมด</div><div class="stat-val">${totalMachines}</div></div>
      <div class="stat-tile"><div class="stat-label">ออนไลน์ (ตอบกลับ)</div><div class="stat-val" style="color:var(--success)">${onlineCount}</div></div>
      <div class="stat-tile"><div class="stat-label">input-id เหลือรวม</div><div class="stat-val" style="color:var(--accent)">${inputIdTotal}</div></div>
      <div class="stat-tile"><div class="stat-label">ไฟล์ ${cfg.label} รวม</div><div class="stat-val" style="color:var(--accent)">${grandTotal}</div></div>
      <div class="stat-tile"><div class="stat-label">id ที่ตรงชื่อฮีโร่</div><div class="stat-val" style="color:var(--success)">${matchedTotal}</div></div>
      <div class="stat-tile"><div class="stat-label">ไฟล์ no-hero รวม</div><div class="stat-val" style="color:var(--warning)">${noHeroTotal.toLocaleString()}</div></div>
      <div class="stat-tile"><div class="stat-label">จำนวนแบบ (combo)</div><div class="stat-val">${sorted.length}</div></div>
    </div>
    ${loadStates.length ? dashInlineProgress(loadStates, loadDone) : ''}
    ${loadStates.length && (loadDone < loadStates.length || loadStates.some(s => s.state !== 'success'))
      ? `<div class="agent-stats pes-load-grid">${loadStatusRows}</div>` : ''}
    <div class="pick-panel" style="margin:0 0 18px">
      <div class="pick-head" style="margin-bottom:0">
        <span class="pick-title">🚫 ไฟล์ใน pes/no-hero <span style="color:var(--text-dim); font-weight:400">— ${noHeroTotal.toLocaleString()} ไฟล์ จากเครื่องที่เลือก</span></span>
        <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer">
          <input type="checkbox" id="pesNoHeroMove" style="width:auto">
          <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
        </label>
        <button class="btn btn-primary" id="pesNoHeroBtn" onclick="pesExportNoHero()" ${noHeroTotal ? '' : 'disabled'}>📦 โหลด no-hero เป็น ZIP</button>
        <button class="btn" id="pesNoHeroMoveBtn" style="border-color:var(--danger); color:var(--danger)"
          onclick="pesExportNoHero(true)" ${noHeroTotal ? '' : 'disabled'}
          title="zip แล้วลบต้นทางทุกเครื่องหลังส่งขึ้น server สำเร็จ (ถามยืนยันก่อน)">📤 ย้ายออกมา</button>
      </div>
      <div id="pesNoHeroProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="pesNoHeroMsg" style="color:var(--text-secondary)"></span>
          <span id="pesNoHeroPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="pesNoHeroBar" style="width:0%"></div></div>
      </div>
    </div>
    ${folderCards ? `<h3 style="margin:4px 0 10px; font-size:14px; color:var(--text-secondary)">
      แยกตามโฟลเดอร์ใน ${cfg.label} <span style="color:var(--text-dim); font-weight:400">— กดการ์ดเพื่อติ๊กเลือกโฟลเดอร์ที่จะโหลด</span></h3>
    <div class="hero-grid">${folderCards}</div>` : ''}

    <div class="pick-panel" style="margin:14px 0 18px">
      <div class="pick-head">
        <span class="pick-title">📦 โหลดโฟลเดอร์ที่ติ๊กออกมาเป็น .zip ไฟล์เดียว
          <span style="color:var(--text-dim); font-weight:400">— รวมจาก ${onlineCount} เครื่อง</span></span>
        <button class="btn" onclick="pesPickAll(true)">ติ๊กทุกโฟลเดอร์</button>
        <button class="btn" onclick="pesPickAll(false)">เอาออกทั้งหมด</button>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer">
          <input type="checkbox" id="pesAllMove" style="width:auto">
          <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
        </label>
        <button class="btn btn-primary" id="pesAllBtn" onclick="pesExportAll('${kind}')">📦 โหลดที่ติ๊ก</button>
      </div>
      <div id="pesAllProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="pesAllMsg" style="color:var(--text-secondary)"></span>
          <span id="pesAllPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="pesAllBar" style="width:0%"></div></div>
      </div>
      <div style="font-size:11px; color:var(--text-dim); margin-top:8px">
        ในไฟล์ zip จะแยกเป็นโฟลเดอร์ hero1/ hero2/ ตามเดิม · ไฟล์ชื่อซ้ำข้ามเครื่องจะเติมชื่อเครื่องต่อท้ายให้
      </div>
    </div>
    ${nameCards ? `<h3 style="margin:22px 0 10px; font-size:14px; color:var(--text-secondary)">รวมรายชื่อที่เจอ — ทุกเครื่องรวมกัน (ชื่อเดียวกันคนละ combo บวกรวมกัน)</h3>
    <div class="hero-grid big">${nameCards}</div>` : ''}
    <h3 style="margin:22px 0 10px; font-size:14px; color:var(--text-secondary)">แยกตามไฟล์ (combo) — ไฟล์ที่มี 2 ชื่อนับเป็นชุดเดียว</h3>
    <div class="hero-grid big">${cards}</div>
    <div id="dashNoResult" style="display:none; text-align:center; padding:36px; color:var(--text-dim)">🔍 ไม่พบชื่อที่ค้นหา</div>
    <h3 style="margin:24px 0 12px; font-size:14px; color:var(--text-secondary)">รายเครื่อง — input-id ที่เหลือ + ${cfg.label}</h3>
    <div class="agent-stats">${agentRows}</div>
  `;
  pesSyncPick();      // ตั้งป้ายบนปุ่มให้ตรงกับโฟลเดอร์ที่ติ๊กไว้
}

// forceMove=true มาจากปุ่ม "📤 ย้ายออกมา" (ไม่สนช่องติ๊ก) ส่วนปุ่มโหลดดูจากช่องติ๊ก
function pesExportNoHero(forceMove) {
  const move = forceMove === true ? true : !!(document.getElementById('pesNoHeroMove') || {}).checked;
  return rfRunExport({
    mode: 'flat', key: '', subpath: 'no-hero', base: 'pes',
    scope: _dashScope.hero, move: move,
    label: (move ? 'move_' : '') + 'no-hero',
    fileName: (move ? 'move_' : '') + 'no-hero.zip',
    confirmText: '⚠️ ย้ายไฟล์ทั้งหมดใน pes/no-hero ออกจากเครื่องที่เลือก ?',
    ui: { btn: forceMove === true ? 'pesNoHeroMoveBtn' : 'pesNoHeroBtn',
          prog: 'pesNoHeroProg', msg: 'pesNoHeroMsg', bar: 'pesNoHeroBar', pct: 'pesNoHeroPct' },
  });
}

// ── ติ๊กเลือกโฟลเดอร์ (hero1/hero2/…) แล้วโหลดเฉพาะที่ติ๊ก ──
function pesTogglePick(g) {
  _pesPickTouched = true;
  if (_pesPick.has(g)) _pesPick.delete(g); else _pesPick.add(g);
  pesSyncPick();
}

function pesPickAll(on) {
  _pesPickTouched = true;
  _pesPick.clear();
  if (on) _pesFolders.forEach(g => _pesPick.add(g));
  pesSyncPick();
}

// อัปเดตหน้าตาการ์ด + ป้ายบนปุ่มให้ตรงกับที่ติ๊กไว้
function pesSyncPick() {
  let files = 0;
  _pesFolders.forEach(g => {
    const on = _pesPick.has(g);
    if (on) files += _pesFolderFiles[g] || 0;
    const card = document.getElementById('pesFold_' + g);
    if (card) {
      card.classList.toggle('picked', on);
      const cb = card.querySelector('input[type=checkbox]');
      if (cb) cb.checked = on;
    }
  });
  const btn = document.getElementById('pesAllBtn');
  if (btn) {
    btn.disabled = _pesPick.size === 0;
    btn.textContent = _pesPick.size
      ? `📦 โหลด ${_pesPick.size} โฟลเดอร์ (${files.toLocaleString()} ไฟล์)`
      : '📦 ยังไม่ได้ติ๊กโฟลเดอร์';
  }
}

// โหลดโฟลเดอร์ที่ติ๊กของทุกเครื่องรวมเป็น zip เดียว
function pesExportAll(kind) {
  const cfg = DASH_KINDS[kind];
  const picked = [..._pesPick];
  if (!picked.length) { toast('ยังไม่ได้ติ๊กโฟลเดอร์ที่จะโหลด', 'error'); return; }
  const move = !!(document.getElementById('pesAllMove') || {}).checked;
  const tag = picked.length === _pesFolders.length ? cfg.label : picked.join('_');
  return rfRunExport({
    mode: 'flat', key: '', move: move, groups: picked,
    subpath: cfg.subpath, base: 'pes',
    scope: _dashScope[kind],
    label: (move ? 'move_' : '') + tag,
    fileName: (move ? 'move_' : '') + tag + '.zip',
    confirmText: `⚠️ ย้ายไฟล์ใน ${picked.join(', ')} ออกจากเครื่องที่เลือก ?`,
    ui: { btn: 'pesAllBtn', prog: 'pesAllProg', msg: 'pesAllMsg', bar: 'pesAllBar', pct: 'pesAllPct' },
  });
}

// ═══════════════════════════════════════════════════════════
//  DASHBOARD รายเครื่อง (นับไฟล์ในโฟลเดอร์) — input-id และ backup แยกหน้ากัน โครงเดียวกัน
// ═══════════════════════════════════════════════════════════
const FOLDER_DASH = {
  inputid: { subpath: 'input-id', base: 'pes', title: '📥 Dashboard input-id — ไฟล์ที่เหลือรายเครื่อง', label: 'input-id', reopen: 'openInputIdDashboard' },
  backup:  { subpath: 'backup',   base: 'main', title: '🗄️ Dashboard Backup — ไฟล์ backup รายเครื่อง (Line Ranger)', label: 'backup', reopen: 'openBackupDashboard' },
  fastrandom: { subpath: 'fast-random', base: 'pes', title: '🎲 Dashboard fast-random — รวมทุกเครื่อง', label: 'fast-random', reopen: 'openFastRandomDashboard' },
  bottiket: { subpath: 'bot-tiket', filesub: 'bot-tiket\\backup', base: 'bot-tiket', title: '🎫 Dashboard bot-tiket — ไฟล์ backup รายเครื่อง (.xml)', label: 'bot-tiket backup', reopen: 'openBottiketDashboard', runbat: 'start.bat' },
  // ปุ่ม "โหลดทั้งหมด" ของหน้า Dashboard Line Ranger (backup-id ทั้งโฟลเดอร์ รวมทุกชุดย่อย เก็บโครงโฟลเดอร์ไว้ใน zip)
  rangerid: { subpath: 'backup-id', base: 'main', title: '🏹 Dashboard Line Ranger', label: 'backup-id', reopen: 'openRangerDashboard' },
  // login-success ของ Line Ranger: ไฟล์ id ที่ล็อกอินสำเร็จ (ชื่อไฟล์ไม่มีชื่อฮีโร่ → ใช้แดชบอร์ดนับรายเครื่อง + โหลด/ย้ายทั้งหมด)
  loginsuccess: { subpath: 'login-success', base: 'main', title: '✅ Dashboard login-success — ไฟล์ที่ล็อกอินสำเร็จ รายเครื่อง (Line Ranger)', label: 'login-success', reopen: 'openLoginSuccessDashboard' },
  // no-hero ของบอท PES: id ที่สุ่มแล้วไม่เจอฮีโร่ที่ต้องการ — นับรายเครื่อง + โหลด/ย้ายออกมาทั้งหมด
  // input-id ของ Line Ranger — โชว์รวมอยู่ในหน้า Dashboard Backup ไม่มีหน้าของตัวเอง
  // มีไว้ให้ปุ่มแบ่งไฟล์/โหลด .zip ใช้ config ชุดเดียวกับ dashboard อื่น
  lgrinput: { subpath: 'input-id', base: 'main', title: '📥 input-id (Line Ranger)', label: 'input-id', reopen: 'openBackupRich' },
  rangerinput: { subpath: 'input-id', base: 'main', title: '📥 Dashboard input-id (Line Ranger) — ไฟล์ .xml รายเครื่อง', label: 'input-id (.xml)', reopen: 'openRangerInputDashboard', recursive: true, exts: ['.xml'], count_only: true },
  nohero: { subpath: 'no-hero', base: 'pes', title: '🚫 Dashboard no-hero — ไฟล์ที่ไม่เจอฮีโร่ รายเครื่อง (PES)', label: 'no-hero', reopen: 'openNoHeroDashboard',
            moveTo: { subpath: 'check-coin', label: 'check-coin' } },
};
let _folderScope = { inputid: 'ALL', backup: 'ALL', fastrandom: 'ALL', bottiket: 'ALL', rangerid: 'ALL', loginsuccess: 'ALL', nohero: 'ALL', lgrinput: 'ALL', rangerinput: 'ALL' };
function openNoHeroDashboard() { return openFolderDash('nohero'); }
function openLoginSuccessDashboard() { return openFolderDash('loginsuccess'); }

function openInputIdDashboard() { return openFolderDash('inputid'); }
function openRangerInputDashboard() { return openFolderDash('rangerinput'); }
function openBackupDashboard() { return openBackupRich(); }   // Backup โชว์ breakdown ข้างในแบบ PES (นับ .xml)
function openFastRandomDashboard() { return openFolderDash('fastrandom'); }
function openBottiketDashboard() { return openFolderDash('bottiket'); }

// นับไฟล์ในโฟลเดอร์ <base>/<subpath> ของเครื่องนั้น (ไม่ throw — คืน object เสมอ)
// ══════════════════════════════════════════════════════════════
//  ยิงคำสั่งหาเครื่องลูกแบบขนานได้
//  ของเดิมใช้ socket.once('request_sent') ซึ่งเป็น listener ตัวเดียวร่วมกันทั้งหน้า
//  ยิงพร้อมกันหลายตัวแล้วคำตอบสลับคู่กัน เลยต้องเข้าคิวทีละเครื่อง — 29 เครื่อง
//  คูณ timeout 20 วิ ทำให้หน้า dashboard ค้างนานมากถ้ามีเครื่องไม่ตอบไม่กี่ตัว
//  ตอนนี้แนบ ref เฉพาะตัวไปกับคำสั่ง แล้ว server สะท้อนกลับมาใน request_sent
//  จับคู่ได้ถูกตัวเสมอ จึงยิงพร้อมกันได้
// ══════════════════════════════════════════════════════════════
const _rpcWait = new Map();          // ref -> ตัวรับ request_id
const _rpcPending = new Set();       // finish() ของทุก rpc ที่ยังรออยู่ ใช้ bail รวม
let _rpcSeq = 0;
let _rpcBound = false;

function _rpcBind() {
  if (_rpcBound) return;
  _rpcBound = true;
  socket.on('request_sent_ref', (d) => {
    const w = d && d.ref ? _rpcWait.get(d.ref) : null;
    if (!w) return;                  // ไม่มี ref = คำสั่งจากที่อื่นในหน้า ปล่อยผ่าน
    _rpcWait.delete(d.ref);
    w(d);
  });
}

// ส่งคำสั่ง 1 อย่างไปเครื่องเดียว แล้วรอคำตอบ — ไม่ throw คืน object เสมอ
function rpc(agentId, eventName, payload, waitMs) {
  _rpcBind();
  const ref = 'r' + (++_rpcSeq) + '_' + Date.now().toString(36);
  const wait = waitMs === undefined ? 20000 : waitMs;
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => {
      if (done) return;
      done = true;
      _rpcWait.delete(ref); _rpcPending.delete(finish);
      resolve(v || {});
    };
    _rpcPending.add(finish);
    _rpcWait.set(ref, (d) => {
      if (!d.request_id) { finish({ error: d.error || 'ส่งคำสั่งไม่สำเร็จ' }); return; }
      socket.once('response_' + d.request_id, (resp) => finish(resp));
    });
    socket.emit(eventName, Object.assign({ agent_id: agentId, ref: ref }, payload || {}));
    if (wait > 0) setTimeout(() => finish({ error: 'หมดเวลา (เครื่องไม่ตอบ)' }), wait);
  });
}

// ปลด rpc ทุกตัวที่ยังค้างในหน้า — ใช้ตอน user กดปุ่ม "ข้ามเครื่องที่ยังรอ"
function rpcBailAll(msg) {
  const list = Array.from(_rpcPending);
  _rpcPending.clear();
  for (const f of list) { try { f({ error: msg || 'ข้ามเครื่องที่ค้าง' }); } catch (e) {} }
}

// ทำงานกับหลายเครื่องพร้อมกัน แต่จำกัดจำนวนที่วิ่งพร้อมกัน (กัน server/เน็ตสำลัก)
// คืนผลเรียงตามลำดับเดิมเสมอ
const RPC_PARALLEL = 32;
// onEach(i, result) ถูกเรียกทันทีที่แต่ละเครื่องตอบ — เอาไว้อัปเดตแถบความคืบหน้า
async function pMap(items, fn, limit, onEach) {
  const out = new Array(items.length);
  let next = 0;
  const worker = async () => {
    while (true) {
      const i = next++;
      if (i >= items.length) return;
      out[i] = await fn(items[i], i);
      if (onEach) { try { onEach(i, out[i]); } catch (e) {} }
    }
  };
  await Promise.all(Array.from({ length: Math.min(limit || RPC_PARALLEL, items.length) }, worker));
  return out;
}

// ══════════════════════════════════════════════════════════════
//  แผงความคืบหน้าตอนดึงข้อมูล — ใช้ร่วมกันทุก dashboard
//  เดิมหน้าว่างเปล่าจนกว่าเครื่อง "สุดท้าย" จะตอบ เครื่องที่ปิดอยู่กิน timeout 20 วิเต็ม
//  เลยดูเหมือนค้างทั้งที่ส่วนใหญ่ตอบมาตั้งนานแล้ว — ตอนนี้เห็นสดๆ ว่าใครตอบแล้ว/ยัง
// ══════════════════════════════════════════════════════════════
let _dlState = null;

function dashLoaderHtml(agents, label) {
  const names = (agents || []).map(a => a.name || a.hostname || a.agent_id);
  _dlState = { total: names.length, done: 0, ok: 0, err: 0, t0: Date.now(), timer: null };
  const dots = names.map((n, i) =>
    `<span class="dl-dot wait" id="dl_d_${i}">${escHtml(n)}</span>`).join('');
  // นาฬิกาเดินเอง ให้รู้ว่าไม่ได้ค้าง
  setTimeout(() => {
    if (!_dlState) return;
    _dlState.timer = setInterval(() => {
      const el = document.getElementById('dlTime');
      if (!el || !_dlState) { if (_dlState && _dlState.timer) clearInterval(_dlState.timer); return; }
      el.textContent = ((Date.now() - _dlState.t0) / 1000).toFixed(1) + ' วิ';
    }, 100);
  }, 0);
  return `
    <div class="dl-wrap">
      <div class="dl-head">
        <div class="spinner"></div>
        <span>${escHtml(label || 'กำลังดึงข้อมูลจากเครื่องลูก')}</span>
        <span class="dl-time" id="dlTime">0.0 วิ</span>
        <span style="flex:1"></span>
        <button class="btn" id="dlBail" onclick="dashLoaderBail()" title="ไม่รอเครื่องที่ยังไม่ตอบ — ใช้เท่าที่ได้" style="font-size:12px; padding:5px 10px">⏭ ข้ามเครื่องที่ยังรอ</button>
      </div>
      <div class="dl-big"><span id="dlDone">0</span> <span>/ ${names.length}</span></div>
      <div class="dl-sub">เครื่องที่ตอบแล้ว</div>
      <div class="dl-track"><div class="dl-bar" id="dlBar"></div></div>
      <div class="dl-legend">
        <span style="color:var(--success)">✓ สำเร็จ <b id="dlOk">0</b></span>
        <span style="color:var(--danger)">✕ ไม่ตอบ <b id="dlErr">0</b></span>
        <span style="color:var(--text-dim)">⋯ รออยู่ <b id="dlWait">${names.length}</b></span>
      </div>
      <div class="dl-dots">${dots}</div>
    </div>`;
}

// ปุ่ม "ข้ามเครื่องที่ยังรอ" — ตัด rpc ที่ค้างทิ้ง เครื่องนั้นจะกลายเป็น "ไม่ตอบ" ให้ pMap เดินต่อ
function dashLoaderBail() {
  const b = document.getElementById('dlBail');
  if (b) { b.disabled = true; b.textContent = '⏳ กำลังข้าม...'; }
  rpcBailAll('ข้ามโดยผู้ใช้');
}

// เรียกทุกครั้งที่เครื่องหนึ่งตอบ — ok=false คือไม่ตอบ/ผิดพลาด
function dashLoaderTick(i, ok) {
  const st = _dlState;
  if (!st) return;
  st.done++;
  if (ok) st.ok++; else st.err++;
  const dot = document.getElementById('dl_d_' + i);
  if (dot) { dot.classList.remove('wait'); dot.classList.add(ok ? 'ok' : 'err'); }
  const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
  set('dlDone', st.done); set('dlOk', st.ok); set('dlErr', st.err);
  set('dlWait', st.total - st.done);
  const bar = document.getElementById('dlBar');
  if (bar) bar.style.width = Math.round(st.done * 100 / Math.max(1, st.total)) + '%';
  // ถ้าตอบมาเกิน 90% แล้ว ให้นับถอยหลัง 20 วิเพื่อข้ามเครื่องที่ค้างโดยอัตโนมัติ
  // ไม่ต้องให้ user มานั่งกดเอง (ก่อนหน้านี้ 28/29 รอตลอดชาติเพราะเครื่องเดียวค้าง)
  if (!st.autoBail && st.total > 1 && (st.total - st.done) <= Math.max(1, Math.ceil(st.total * 0.1))) {
    st.autoBail = setTimeout(() => {
      if (_dlState && _dlState.done < _dlState.total) rpcBailAll('หมดเวลาอัตโนมัติ (รอเครื่องอื่นนานเกิน 20 วิ)');
    }, 20000);
  }
}

// แถบความคืบหน้าแบบบาง สำหรับหน้าที่วาดผลใหม่ทุกครั้งที่มีเครื่องตอบ (เช่น Dashboard PES)
// โหลดครบแล้วจะยุบเหลือสรุปบรรทัดเดียว ไม่เกะกะ
function dashInlineProgress(states, done) {
  const total = states.length;
  const ok = states.filter(s => s.state === 'success').length;
  const warn = states.filter(s => s.state === 'warning').length;
  const err = states.filter(s => s.state === 'error').length;
  const pct = Math.round(done * 100 / Math.max(1, total));
  const finished = done >= total;
  const head = finished
    ? `<span style="color:var(--success)">✓ โหลดครบ ${total} เครื่อง</span>`
    : `<span class="spinner" style="width:13px;height:13px;border-width:2px;margin:0;display:inline-block;vertical-align:-2px"></span>
       <span style="margin-left:7px">กำลังโหลด <b>${done}</b>/<b>${total}</b> เครื่อง</span>`;
  const bits = [
    ok ? `<span style="color:var(--success)">✓ ${ok}</span>` : '',
    warn ? `<span style="color:var(--warning)">⚠ ${warn}</span>` : '',
    err ? `<span style="color:var(--danger)">✕ ${err}</span>` : '',
  ].filter(Boolean).join('<span style="color:var(--text-dim)"> · </span>');
  return `
    <div style="margin:14px 0 10px">
      <div style="display:flex; align-items:center; gap:10px; font-size:13px; color:var(--text-secondary); margin-bottom:7px">
        <span>${head}</span><span style="flex:1"></span><span style="font-size:12px">${bits}</span>
      </div>
      ${finished && !warn && !err ? '' :
        `<div class="dl-track"><div class="dl-bar" style="width:${pct}%"></div></div>`}
    </div>`;
}

function dashLoaderStop() {
  if (_dlState) {
    if (_dlState.timer) clearInterval(_dlState.timer);
    if (_dlState.autoBail) clearTimeout(_dlState.autoBail);
  }
  _dlState = null;
}

// ใส่ต่อท้าย pMap ของ dashboard: อัปเดตแถบความคืบหน้าให้อัตโนมัติ
function dlTick(okOf) {
  return (i, r) => dashLoaderTick(i, okOf ? okOf(r) : !(r && r.error));
}

function countFolderOnAgent(agentId, subpath, base, opts) {
  // 90 วิ: โฟลเดอร์ใหญ่ยังนับทัน · เครื่องที่ค้าง/ตายหลุดออกเองได้ ไม่ลากหน้าค้าง
  // opts.recursive + opts.exts: rangerinput ใช้เพื่อเห็น .xml ที่ครอปในโฟลเดอร์ย่อย
  // opts.count_only: นับอย่างเดียว ไม่ส่ง entries กลับ → ไม่ติดเพดาน 5000
  const payload = { subpath: subpath, base_match: base };
  if (opts && opts.recursive) payload.recursive = true;
  if (opts && opts.exts && opts.exts.length) payload.exts = opts.exts;
  if (opts && opts.count_only) payload.count_only = true;
  return rpc(agentId, 'request_list_ids', payload, 90000);
}

// ═══════════════════════════════════════════════════════════
//  Dashboard play-stage — ไฟล์ .xml ของ Line Ranger ใน main\<โฟลเดอร์>
//  แยกตามเลข stage ในชื่อไฟล์ (play-stage30 / play-stage100 / play-stage150 ...)
//  ชื่อโฟลเดอร์พิมพ์เองได้ในหน้า เผื่อแต่ละชุดตั้งชื่อไม่เหมือนกัน
// ═══════════════════════════════════════════════════════════
const PLAY_FOLDER_KEY = 'playFolder';
let _playScope = 'ALL';
let _playData = null;
let _playFolder = 'play-stage30-100-150';
let _playOpen = {};              // agent_id → เปิด/ปิดการ์ด
let _playQuery = '';             // ตัวกรองชื่อไฟล์
try { _playFolder = localStorage.getItem(PLAY_FOLDER_KEY) || 'play-stage30-100-150'; } catch (e) {}

function _playSetFolder(v) {
  _playFolder = (v || '').trim().replace(/^[\\/]+|[\\/]+$/g, '') || 'play-stage30-100-150';
  try { localStorage.setItem(PLAY_FOLDER_KEY, _playFolder); } catch (e) {}
  openPlayDashboard();
}

async function openPlayDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const allAgents = agentsData || [];
  if (_playScope !== 'ALL' && !allAgents.some(a => a.agent_id === _playScope)) _playScope = 'ALL';
  const agents = _playScope === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === _playScope);

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🎮 play-stage — main\\${escHtml(_playFolder)}</h2>
      ${pcSelectHtml(_playScope, '_playScope=this.value; openPlayDashboard()')}
      <button class="btn btn-primary" onclick="openPlayDashboard()">🔄 รีเฟรช</button>
    </div>
    ${dashLoaderHtml(agents, 'กำลังดึงข้อมูลจาก main\\' + _playFolder)}`;
  if (!allAgents.length) { content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>'; return; }

  const perAgent = [];
  let grandTotal = 0, onlineCount = 0;
  const res = await pMap(agents, a => countFolderOnAgent(a.agent_id, _playFolder, 'main'), null, dlTick());
  agents.forEach((a, i) => {
    const name = a.name || a.hostname || a.agent_id;
    const r = res[i];
    if (r && r.error) { perAgent.push({ agent_id: a.agent_id, name, error: r.error }); return; }
    onlineCount++;
    if (r && r.exists === false) { perAgent.push({ agent_id: a.agent_id, name, exists: false, files: [] }); return; }
    const files = (r.entries || [])
      .map(full => ({ full: String(full), name: String(full).split(/[\\/]/).pop() }))
      .filter(f => /\.xml$/i.test(f.name))
      .sort((x, y) => x.name.localeCompare(y.name, undefined, { numeric: true }));
    grandTotal += files.length;
    perAgent.push({ agent_id: a.agent_id, name, files });
  });
  _playData = { perAgent, totalMachines: agents.length, onlineCount, grandTotal };
  dashLoaderStop(); _renderPlay();
}

// เอาเฉพาะไฟล์ที่ชื่อเข้ากับคำค้นในช่องค้นหา
function _playFilter(files) {
  const q = _playQuery.trim().toLowerCase();
  if (!q) return files;
  return files.filter(f => f.name.toLowerCase().includes(q));
}

// 1 แถว 1 ไฟล์ พร้อมปุ่มโหลด
function _playFileRow(agentId, f) {
  const esc = escAttr(agentId);
  return `<div class="file-row" style="display:flex; align-items:center; justify-content:space-between; padding:6px 8px; border-bottom:1px solid var(--border); font-size:13px">
    <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; flex:1; margin-right:8px" title="${escAttr(f.full)}">📄 ${escHtml(f.name)}</span>
    <button class="btn" style="padding:4px 10px; font-size:12px" onclick="downloadFileFrom('${esc}','${escAttr(f.full)}','${escAttr(f.name)}')" title="ดาวน์โหลด">💾</button>
  </div>`;
}

function _playToggle(agentId) {
  _playOpen[agentId] = !_playOpen[agentId];
  _renderPlay();
}

function _playSearch(v) {
  _playQuery = v || '';
  // อัปเดตเฉพาะส่วนรายการ ไม่ต้องวาดใหม่ทั้งหน้า (ไม่งั้นช่องค้นหาจะเสียโฟกัส)
  const list = document.getElementById('playList');
  if (list) list.innerHTML = _playListHtml();
}

function _playListHtml() {
  if (!_playData) return '';
  return _playData.perAgent.map(p => {
    if (p.error) {
      return `<div class="mid-card" style="padding:10px"><div class="mid-name">🖥️ ${escHtml(p.name)}</div>
        <div style="color:var(--danger); font-size:12px; margin-top:4px">${escHtml(p.error)}</div></div>`;
    }
    if (p.exists === false) {
      return `<div class="mid-card" style="padding:10px"><div class="mid-name">🖥️ ${escHtml(p.name)}</div>
        <div style="color:var(--warning); font-size:12px; margin-top:4px">ไม่พบ ${escHtml(_playFolder)}</div></div>`;
    }
    const filtered = _playFilter(p.files);
    const open = !!_playOpen[p.agent_id];
    const esc = escAttr(p.agent_id);
    const rows = open
      ? (filtered.length
          ? filtered.slice(0, 500).map(f => _playFileRow(p.agent_id, f)).join('')
            + (filtered.length > 500 ? `<div style="padding:6px 8px; font-size:12px; color:var(--text-dim)">แสดง 500/${filtered.length} ไฟล์ — ใช้ช่องค้นหาเพื่อกรอง</div>` : '')
          : '<div style="padding:8px; font-size:12px; color:var(--text-dim)">ไม่มีไฟล์ตรงคำค้น</div>')
      : '';
    return `<div class="mid-card" style="padding:0; overflow:hidden">
      <div style="padding:10px 12px; cursor:pointer; display:flex; justify-content:space-between; align-items:center; background:var(--bg-card)"
           onclick="_playToggle('${esc}')">
        <div class="mid-name" style="margin:0">${open ? '▼' : '▶'} 🖥️ ${escHtml(p.name)}
          <span style="color:var(--text-dim); font-weight:400">(${p.files.length} ไฟล์${_playQuery ? ' · ตรงคำค้น ' + filtered.length : ''})</span></div>
      </div>
      ${rows}
    </div>`;
  }).join('');
}

function _renderPlay() {
  if (!_playData) return;
  const { totalMachines, onlineCount, grandTotal } = _playData;
  const content = document.getElementById('contentArea');
  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🎮 play-stage — main\\${escHtml(_playFolder)}</h2>
      <label style="display:flex; align-items:center; gap:6px; font-size:13px; white-space:nowrap" title="ชื่อโฟลเดอร์ใต้ main ที่เก็บไฟล์ .xml">
        📁 main\\<input type="text" id="playFolderIn" value="${escAttr(_playFolder)}" style="width:170px; padding:6px 8px"
          onchange="_playSetFolder(this.value)" onkeydown="if(event.key==='Enter')_playSetFolder(this.value)"></label>
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาชื่อไฟล์..." value="${escAttr(_playQuery)}" oninput="_playSearch(this.value)">
      ${pcSelectHtml(_playScope, '_playScope=this.value; openPlayDashboard()')}
      <button class="btn btn-primary" onclick="openPlayDashboard()">🔄 รีเฟรช</button>
    </div>
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องทั้งหมด</div><div class="stat-val">${totalMachines}</div></div>
      <div class="stat-tile"><div class="stat-label">ออนไลน์</div><div class="stat-val" style="color:var(--success)">${onlineCount}</div></div>
      <div class="stat-tile"><div class="stat-label">ไฟล์ .xml ทั้งหมด</div><div class="stat-val" style="color:var(--accent)">${grandTotal.toLocaleString()}</div></div>
    </div>

    <div class="pick-panel" style="margin-top:14px">
      <div class="pick-head" style="margin-bottom:0; justify-content:space-between; align-items:center">
        <span class="pick-title">📦 โหลดทั้งหมดเป็น .zip ไฟล์เดียว
          <span style="color:var(--text-dim); font-weight:400">— รวมจาก ${onlineCount} เครื่อง · ${grandTotal.toLocaleString()} ไฟล์</span></span>
        <div style="display:flex; gap:8px; align-items:center">
          <label style="display:flex; align-items:center; gap:6px; font-size:12px; cursor:pointer">
            <input type="checkbox" id="pyMove" style="width:auto">
            <span>ย้ายออก (ลบต้นทาง)</span>
          </label>
          <button class="btn btn-primary" id="pyBtn" onclick="_playExport()" ${grandTotal ? '' : 'disabled'}>📦 โหลด .zip</button>
          <button class="btn" id="pyMoveBtn" style="border-color:var(--danger); color:var(--danger)" onclick="_playExport(true)" ${grandTotal ? '' : 'disabled'}
            title="zip แล้วลบต้นทางทุกเครื่องหลังส่งขึ้น server สำเร็จ">📤 ย้าย</button>
        </div>
      </div>
      <div id="pyProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="pyMsg" style="color:var(--text-secondary)"></span>
          <span id="pyPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="pyBar" style="width:0%"></div></div>
      </div>
    </div>

    <h3 style="margin:16px 0 8px; font-size:13px; color:var(--text-secondary)">รายเครื่อง — คลิกชื่อเครื่องเพื่อกาง/พับรายการไฟล์</h3>
    <div id="playList" style="display:flex; flex-direction:column; gap:8px">${_playListHtml()}</div>`;
}

// 📦 โหลด .xml ทั้งหมดในโฟลเดอร์ เป็น zip ไฟล์เดียว
function _playExport(forceMove) {
  if (!_playData) return;
  const move = forceMove === true ? true : !!(document.getElementById('pyMove') || {}).checked;
  const label = 'play_' + _playFolder;
  return rfRunExport({
    mode: 'flat', key: '', move: move,
    subpath: _playFolder, base: 'main',
    scope: _playScope,
    pats_re: ['\\.xml$'], pats_not: false,
    label: (move ? 'move_' : '') + label,
    fileName: (move ? 'move_' : '') + label + '.zip',
    confirmText: `⚠️ ย้ายไฟล์ .xml ทั้งหมดใน main\\${_playFolder} ออกจากเครื่องที่เลือก ?`,
    ui: { btn: forceMove === true ? 'pyMoveBtn' : 'pyBtn', prog: 'pyProg', msg: 'pyMsg', bar: 'pyBar', pct: 'pyPct' },
  });
}

// ═══ Dashboard เช็ค 7 วัน (โฟลเดอร์ 7day-check) — นับตามแบบ [7=7],[7=4]... ═══
let _sevenScope = 'ALL';
let _sevenBase = 'main';          // โฟลเดอร์เกม (main = Line Ranger, เปลี่ยนได้ใน dropdown)
let _sevenPicked = 'ALL';         // แบบที่เลือกกรอง
let _sevenData = null;

function _sevenCmp(a, b) {         // เรียง 7/7, 7/6, 7/4 ... (Y มากไปน้อย), 'อื่นๆ' ท้ายสุด
  const pa = a.split('/').map(Number), pb = b.split('/').map(Number);
  if (isNaN(pb[1])) return -1;
  if (isNaN(pa[1])) return 1;
  return (pb[1] - pa[1]) || (pb[0] - pa[0]);
}
function _sevenBaseSel() {
  const opt = (v, t) => `<option value="${v}"${_sevenBase===v?' selected':''}>${t}</option>`;
  return `<select class="btn project-select" title="โฟลเดอร์เกม" onchange="_sevenBase=this.value; openSevenDayDashboard()">`
    + opt('main','🏹 main') + opt('pes','⚽ pes') + opt('cookie-run','🍪 cookie-run') + opt('ro','🗡️ ro') + opt('bot-tiket','🎫 bot-tiket') + '</select>';
}

function openSevenDayDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const allAgents = agentsData || [];
  if (_sevenScope !== 'ALL' && !allAgents.some(a => a.agent_id === _sevenScope)) _sevenScope = 'ALL';
  const agents = _sevenScope === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === _sevenScope);
  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">📅 Dashboard เช็ค 7 วัน — 7day-check</h2>
      ${_sevenBaseSel()}
      ${pcSelectHtml(_sevenScope, '_sevenScope=this.value; openSevenDayDashboard()')}
      <button class="btn btn-primary" onclick="openSevenDayDashboard()">🔄 รีเฟรช</button>
    </div>
    ${dashLoaderHtml(agents, 'กำลังดึงข้อมูลจาก ' + _sevenBase + '/7day-check')}`;
  if (!allAgents.length) { content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>'; return; }
  _sevenLoad(agents);
}

async function _sevenLoad(agents) {
  const perAgent = [];
  const catTotal = {};
  let grandTotal = 0, onlineCount = 0;
  const svRes = await pMap(agents, a => countFolderOnAgent(a.agent_id, '7day-check', _sevenBase), null, dlTick());
  agents.forEach((a, ai) => {
    const name = a.name || a.hostname || a.agent_id;
    const r = svRes[ai];
    if (r && r.error) { perAgent.push({ name, error: r.error }); return; }
    onlineCount++;
    if (r && r.exists === false) { perAgent.push({ name, exists: false, cats: {}, total: 0 }); return; }
    const cats = {};
    (r.ids || []).forEach(id => {
      const m = String(id).match(/\[(\d+)\s*=\s*(\d+)\]/);   // [7=7] -> 7/7
      const cat = m ? (m[1] + '/' + m[2]) : 'อื่นๆ';
      cats[cat] = (cats[cat] || 0) + 1;
      catTotal[cat] = (catTotal[cat] || 0) + 1;
      grandTotal++;
    });
    perAgent.push({ name, cats, total: (r.ids || []).length });
  });
  _sevenData = { perAgent, catTotal, totalMachines: agents.length, onlineCount, grandTotal };
  dashLoaderStop(); _render7Day();
}

function _render7Day() {
  if (!_sevenData) return;
  const { perAgent, catTotal, totalMachines, onlineCount, grandTotal } = _sevenData;
  const content = document.getElementById('contentArea');
  const cats = Object.keys(catTotal).sort(_sevenCmp);
  const picked = _sevenPicked;
  const pickedTotal = picked === 'ALL' ? grandTotal : (catTotal[picked] || 0);

  const chip = (c, n, on) => `<div class="stat-tile" style="cursor:pointer;${on?' border-color:var(--accent); box-shadow:0 0 0 1px var(--accent)':''}" onclick="_sevenPicked='${escAttr(c)}'; _render7Day()">
      <div class="stat-label">${escHtml(c==='ALL'?'ทุกแบบ':c)}</div><div class="stat-val" style="color:var(--accent)">${n.toLocaleString()}</div></div>`;
  const chips = chip('ALL', grandTotal, picked==='ALL') + cats.map(c => chip(c, catTotal[c], picked===c)).join('');

  const cards = perAgent.map(p => {
    if (p.error) return `<div class="mid-card" data-name="${escHtml(p.name)}"><div class="mid-name">🖥️ ${escHtml(p.name)}</div><div class="mid-count" style="color:var(--danger); font-size:13px">${escHtml(p.error)}</div></div>`;
    if (p.exists === false) return `<div class="mid-card" data-name="${escHtml(p.name)}"><div class="mid-name">🖥️ ${escHtml(p.name)}</div><div class="mid-count" style="color:var(--warning)">—</div><div class="mid-label">ไม่พบ 7day-check</div></div>`;
    if (picked === 'ALL') {
      const lines = Object.keys(p.cats).sort(_sevenCmp).map(c =>
        `<div style="display:flex; justify-content:space-between; font-size:12px; padding:1px 0"><span>${escHtml(c)}</span><b style="color:var(--accent)">${p.cats[c]}</b></div>`).join('')
        || '<div style="font-size:12px; color:var(--text-dim)">ว่าง</div>';
      return `<div class="mid-card" data-name="${escHtml(p.name)}"><div class="mid-name">🖥️ ${escHtml(p.name)} <span style="color:var(--text-dim); font-weight:400">(${p.total})</span></div><div style="margin-top:6px">${lines}</div></div>`;
    }
    const c = p.cats[picked] || 0;
    return `<div class="mid-card" data-name="${escHtml(p.name)}"><div class="mid-name">🖥️ ${escHtml(p.name)}</div><div class="mid-count" style="color:${c===0?'var(--text-dim)':'var(--accent)'}">${c}</div><div class="mid-label">${escHtml(picked)}</div></div>`;
  }).join('');

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">📅 เช็ค 7 วัน — 7day-check${picked!=='ALL'?' · <b>'+escHtml(picked)+'</b>':''}</h2>
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาเครื่อง..." oninput="filterMidCards(this.value)">
      ${_sevenBaseSel()}
      ${pcSelectHtml(_sevenScope, '_sevenScope=this.value; openSevenDayDashboard()')}
      <button class="btn btn-primary" onclick="openSevenDayDashboard()">🔄 รีเฟรช</button>
    </div>
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องทั้งหมด</div><div class="stat-val">${totalMachines}</div></div>
      <div class="stat-tile"><div class="stat-label">ออนไลน์</div><div class="stat-val" style="color:var(--success)">${onlineCount}</div></div>
      <div class="stat-tile"><div class="stat-label">ไฟล์ทั้งหมด</div><div class="stat-val" style="color:var(--accent)">${grandTotal.toLocaleString()}</div></div>
    </div>
    <h3 style="margin:14px 0 8px; font-size:13px; color:var(--text-secondary)">เลือกแบบ (คลิกกรอง) — 7/7, 7/4 ...</h3>
    <div class="stat-row" style="flex-wrap:wrap; gap:8px">${chips}</div>
    <h3 style="margin:18px 0 8px; font-size:13px; color:var(--text-secondary)">รายเครื่อง</h3>
    <div class="machine-grid">${cards}</div>
    <div id="midNoResult" style="display:none; text-align:center; padding:36px; color:var(--text-dim)">🔍 ไม่พบเครื่อง</div>

    <div class="pick-panel" style="margin-top:18px">
      <div class="pick-head">
        <span class="pick-title">📦 โหลด${picked==='ALL'?'ทุกแบบ':' <b>'+escHtml(picked)+'</b>'} เป็น .zip ไฟล์เดียว
          <span style="color:var(--text-dim); font-weight:400">— รวมจาก ${onlineCount} เครื่อง · ${pickedTotal.toLocaleString()} ไฟล์</span></span>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer">
          <input type="checkbox" id="sdMove" style="width:auto">
          <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
        </label>
        <button class="btn btn-primary" id="sdBtn" onclick="_sevenExport()" ${pickedTotal ? '' : 'disabled'}>
          📦 โหลด${picked==='ALL'?'ทั้งหมด':' '+escHtml(picked)} (${pickedTotal.toLocaleString()} ไฟล์)</button>
        <button class="btn" id="sdMoveBtn" style="border-color:var(--danger); color:var(--danger)" onclick="_sevenExport(true)" ${pickedTotal ? '' : 'disabled'}
          title="zip แล้วลบต้นทางทุกเครื่องหลังส่งขึ้น server สำเร็จ (ถามยืนยันก่อน)">📤 ย้ายออกมา</button>
      </div>
      <div id="sdProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="sdMsg" style="color:var(--text-secondary)"></span>
          <span id="sdPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="sdBar" style="width:0%"></div></div>
      </div>
      <div style="font-size:11px; color:var(--text-dim); margin-top:8px">
        คลิกแบบด้านบน (7/7, 7/4 ...) เพื่อเลือกว่าจะโหลดแบบไหน · ไฟล์ชื่อซ้ำข้ามเครื่องจะเติมชื่อเครื่องต่อท้ายให้
      </div>
    </div>`;
}

// 📦 โหลดไฟล์ใน 7day-check เป็น zip — เอาทั้งหมด หรือเฉพาะแบบที่เลือก (7/7, 7/4 ... หรือ 'อื่นๆ')
function _sevenExport(forceMove) {
  if (!_sevenData) return;
  const picked = _sevenPicked;
  const allCats = Object.keys(_sevenData.catTotal || {});
  const patOf = (c) => '[' + c.split('/').join('=') + ']';       // 7/7 -> [7=7]

  let pats = null, patsNot = false, tag = 'all';
  if (picked === 'อื่นๆ') {
    // 'อื่นๆ' = ไฟล์ที่ไม่มี [X=Y] แบบใดเลย → ส่งทุกแบบที่เจอไปแล้วบอกให้เอา "ที่ไม่ตรง"
    pats = allCats.filter(c => c !== 'อื่นๆ').map(patOf);
    patsNot = true;
    tag = 'other';
  } else if (picked !== 'ALL') {
    pats = [patOf(picked)];
    tag = picked.replace('/', '-');
  }

  const move = forceMove === true ? true : !!(document.getElementById('sdMove') || {}).checked;
  const label = '7day-check_' + _sevenBase + '_' + tag;
  return rfRunExport({
    mode: 'flat', key: '', move: move,
    subpath: '7day-check', base: _sevenBase,
    scope: _sevenScope,
    pats: pats, pats_not: patsNot,
    label: (move ? 'move_' : '') + label,
    fileName: (move ? 'move_' : '') + label + '.zip',
    confirmText: `⚠️ ย้ายไฟล์ ${picked === 'ALL' ? 'ทั้งหมด' : picked} ใน ${_sevenBase}/7day-check ออกจากเครื่องที่เลือก ?`,
    ui: { btn: forceMove === true ? 'sdMoveBtn' : 'sdBtn', prog: 'sdProg', msg: 'sdMsg', bar: 'sdBar', pct: 'sdPct' },
  });
}

// ═══ Dashboard check-coin (pes/check-coin) — ไฟล์ .dat ชื่อแบบ [900]+ASxxxx.dat แยกตามเลขใน [ ] ═══
let _coinScope = 'ALL';
let _coinPicked = new Set();      // เลขที่เลือก (ว่าง = ทุกเลข) เลือกได้หลายเลข
let _coinFilter = null;           // ตัวกรองจากช่องพิมพ์ { raw: '500+', ok: n => ... } — ซ่อนเลขที่ไม่ตรง
let _coinData = null;

function openCoinDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const allAgents = agentsData || [];
  if (_coinScope !== 'ALL' && !allAgents.some(a => a.agent_id === _coinScope)) _coinScope = 'ALL';
  const agents = _coinScope === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === _coinScope);
  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🪙 Dashboard check-coin — pes/check-coin</h2>
      ${pcSelectHtml(_coinScope, '_coinScope=this.value; openCoinDashboard()')}
      <button class="btn btn-primary" onclick="openCoinDashboard()">🔄 รีเฟรช</button>
    </div>
    ${dashLoaderHtml(agents, 'กำลังดึงข้อมูลจาก pes/check-coin')}`;
  if (!allAgents.length) { content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>'; return; }
  _coinLoad(agents);
}

async function _coinLoad(agents) {
  const perAgent = [];
  const numTotal = {};
  let grandTotal = 0, grandCoin = 0, onlineCount = 0;
  const ccRes = await pMap(agents, a => countFolderOnAgent(a.agent_id, 'check-coin', 'pes'), null, dlTick());
  agents.forEach((a, ai) => {
    const name = a.name || a.hostname || a.agent_id;
    const r = ccRes[ai];
    if (r && r.error) { perAgent.push({ name, error: r.error }); return; }
    onlineCount++;
    if (r && r.exists === false) { perAgent.push({ name, exists: false, nums: {}, total: 0, coin: 0 }); return; }
    const nums = {};
    let total = 0, coin = 0;
    (r.entries || []).forEach(p => {
      const fn = String(p).split(/[\\/]/).pop();
      if (!/\.dat$/i.test(fn)) return;                      // เอาเฉพาะ .dat
      const m = fn.match(/\[\s*(\d+)\s*\]/);                // [900]+ASxxx.dat -> 900
      const k = m ? String(Number(m[1])) : 'อื่นๆ';
      nums[k] = (nums[k] || 0) + 1;
      numTotal[k] = (numTotal[k] || 0) + 1;
      total++;
      if (m) coin += Number(m[1]);
    });
    grandTotal += total; grandCoin += coin;
    perAgent.push({ name, nums, total, coin });
  });
  // เลขที่เคยเลือกไว้แต่รอบนี้ไม่มีแล้ว → ตัดออก
  _coinPicked = new Set([..._coinPicked].filter(k => numTotal[k]));
  if (_coinFilter) _coinPicked = new Set(_coinKeysIn(numTotal));   // รีเฟรชแล้วเลขใหม่ที่เข้าเงื่อนไขก็ติดมาด้วย
  _coinData = { perAgent, numTotal, totalMachines: agents.length, onlineCount, grandTotal, grandCoin };
  dashLoaderStop(); _renderCoin();
}

function _coinCmp(a, b) {          // เลขมากไปน้อย, 'อื่นๆ' ท้ายสุด
  if (a === 'อื่นๆ') return 1;
  if (b === 'อื่นๆ') return -1;
  return Number(b) - Number(a);
}
function _coinKeysIn(numTotal) {  // เลขที่ผ่านตัวกรอง (ไม่มีตัวกรอง = ทุกเลข)
  return Object.keys(numTotal).filter(k => !_coinFilter || (k !== 'อื่นๆ' && _coinFilter.ok(Number(k))));
}
function _coinClearFilter() {
  _coinFilter = null; _coinPicked.clear();
  const el = document.getElementById('coinMin'); if (el) el.value = '';
  _renderCoin();
}
function _coinToggle(k) {
  if (k === 'ALL') _coinPicked = _coinFilter ? new Set(_coinKeysIn(_coinData.numTotal)) : new Set();
  else if (_coinPicked.has(k)) _coinPicked.delete(k); else _coinPicked.add(k);
  _renderCoin();
}
function _coinPickMin() {           // 500+ = ตั้งแต่ 500 ขึ้นไป · 500 = แค่ 500 · 500- = น้อยกว่า 500
  const raw = String((document.getElementById('coinMin') || {}).value || '').replace(/\s+/g, '');
  const m = raw.match(/^(\d+)([+-]?)$/);
  if (!raw) return _coinClearFilter();
  if (!m || !_coinData) { toast('ใส่แบบ 500+ / 500 / 500-', 'error'); return; }
  const v = Number(m[1]), op = m[2];
  const ok = op === '+' ? (n => n >= v) : op === '-' ? (n => n < v) : (n => n === v);
  _coinFilter = { raw: raw, ok: ok };
  _coinPicked = new Set(_coinKeysIn(_coinData.numTotal));
  if (!_coinPicked.size) toast(`ไม่มีเลข ${raw}`, 'info');
  _renderCoin();
}

function _renderCoin() {
  if (!_coinData) return;
  const { perAgent, numTotal, totalMachines, onlineCount, grandTotal, grandCoin } = _coinData;
  const content = document.getElementById('contentArea');
  const keys = _coinKeysIn(numTotal).sort(_coinCmp);
  const shownTotal = keys.reduce((s, k) => s + numTotal[k], 0);
  const picked = [..._coinPicked].sort(_coinCmp);
  const all = !picked.length && !_coinFilter;     // มีตัวกรองแต่ไม่ติ๊กเลขไหน = ไม่เลือกอะไร (ห้ามกลายเป็นโหลดทั้งหมด)
  const pickedTotal = all ? grandTotal : picked.reduce((s, k) => s + (numTotal[k] || 0), 0);
  const pickedLabel = all ? 'ทุกเลข' : !picked.length ? 'ยังไม่ได้เลือก' : (picked.length <= 4 ? picked.map(k => k === 'อื่นๆ' ? k : '[' + k + ']').join(', ') : picked.length + ' เลข');
  const minVal = _coinFilter ? _coinFilter.raw : '';

  const chip = (k, n, on) => `<div class="stat-tile" style="cursor:pointer; min-width:84px;${on?' border-color:var(--accent); box-shadow:0 0 0 1px var(--accent)':''}" onclick="_coinToggle('${escAttr(k)}')">
      <div class="stat-label">${k==='ALL'?'ทุกเลข':(k==='อื่นๆ'?k:'['+escHtml(k)+']')}</div><div class="stat-val" style="color:var(--accent)">${n.toLocaleString()}</div></div>`;
  const allOn = _coinFilter ? (picked.length === keys.length && keys.length > 0) : all;
  const chips = (_coinFilter
      ? chip('ALL', shownTotal, allOn).replace('>ทุกเลข<', '>รวม ' + escHtml(_coinFilter.raw) + '<')
      : chip('ALL', grandTotal, allOn)) + keys.map(k => chip(k, numTotal[k], _coinPicked.has(k))).join('');

  const cards = perAgent.map(p => {
    if (p.error) return `<div class="mid-card" data-name="${escHtml(p.name)}"><div class="mid-name">🖥️ ${escHtml(p.name)}</div><div class="mid-count" style="color:var(--danger); font-size:13px">${escHtml(p.error)}</div></div>`;
    if (p.exists === false) return `<div class="mid-card" data-name="${escHtml(p.name)}"><div class="mid-name">🖥️ ${escHtml(p.name)}</div><div class="mid-count" style="color:var(--warning)">—</div><div class="mid-label">ไม่พบ check-coin</div></div>`;
    if (all) {
      const lines = Object.keys(p.nums).sort(_coinCmp).map(k =>
        `<div style="display:flex; justify-content:space-between; font-size:12px; padding:1px 0"><span>${k==='อื่นๆ'?k:'['+escHtml(k)+']'}</span><b style="color:var(--accent)">${p.nums[k]}</b></div>`).join('')
        || '<div style="font-size:12px; color:var(--text-dim)">ว่าง</div>';
      return `<div class="mid-card" data-name="${escHtml(p.name)}"><div class="mid-name">🖥️ ${escHtml(p.name)} <span style="color:var(--text-dim); font-weight:400">(${p.total} ไฟล์)</span></div><div style="margin-top:6px; max-height:180px; overflow:auto">${lines}</div></div>`;
    }
    const c = picked.reduce((s, k) => s + (p.nums[k] || 0), 0);
    return `<div class="mid-card" data-name="${escHtml(p.name)}"><div class="mid-name">🖥️ ${escHtml(p.name)}</div><div class="mid-count" style="color:${c===0?'var(--text-dim)':'var(--accent)'}">${c}</div><div class="mid-label">${escHtml(pickedLabel)}</div></div>`;
  }).join('');

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🪙 check-coin — pes/check-coin${all?'':' · <b>'+escHtml(pickedLabel)+'</b>'}</h2>
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาเครื่อง..." oninput="filterMidCards(this.value)">
      ${pcSelectHtml(_coinScope, '_coinScope=this.value; openCoinDashboard()')}
      <button class="btn btn-primary" onclick="openCoinDashboard()">🔄 รีเฟรช</button>
    </div>
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องทั้งหมด</div><div class="stat-val">${totalMachines}</div></div>
      <div class="stat-tile"><div class="stat-label">ออนไลน์</div><div class="stat-val" style="color:var(--success)">${onlineCount}</div></div>
      <div class="stat-tile"><div class="stat-label">ไฟล์ .dat ทั้งหมด</div><div class="stat-val" style="color:var(--accent)">${grandTotal.toLocaleString()}</div></div>
    </div>
    <h3 style="margin:14px 0 8px; font-size:13px; color:var(--text-secondary); display:flex; align-items:center; gap:8px; flex-wrap:wrap">
      <span>เลือกเลข (คลิกเลือกได้หลายเลข) — [900], [500] ...</span>
      <span style="margin-left:auto; display:flex; gap:6px; align-items:center">
        <input type="text" id="coinMin" placeholder="500+ / 500 / 500-" value="${escAttr(minVal)}" style="width:130px" onkeydown="if(event.key==='Enter')_coinPickMin()"
          title="500+ = ตั้งแต่ 500 ขึ้นไป · 500 = แค่ 500 · 500- = น้อยกว่า 500">
        <button class="btn" onclick="_coinPickMin()">เลือก</button>
        ${_coinFilter ? '<button class="btn" onclick="_coinClearFilter()" title="แสดงทุกเลข">✕ ล้าง</button>' : ''}
      </span>
    </h3>
    <div class="stat-row" style="flex-wrap:wrap; gap:8px">${chips}</div>
    <h3 style="margin:18px 0 8px; font-size:13px; color:var(--text-secondary)">รายเครื่อง</h3>
    <div class="machine-grid">${cards}</div>
    <div id="midNoResult" style="display:none; text-align:center; padding:36px; color:var(--text-dim)">🔍 ไม่พบเครื่อง</div>

    <div class="pick-panel" style="margin-top:18px">
      <div class="pick-head">
        <span class="pick-title">📦 โหลด <b>${escHtml(pickedLabel)}</b> เป็น .zip ไฟล์เดียว
          <span style="color:var(--text-dim); font-weight:400">— รวมจาก ${onlineCount} เครื่อง · ${pickedTotal.toLocaleString()} ไฟล์</span></span>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer">
          <input type="checkbox" id="coinMove" style="width:auto">
          <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
        </label>
        <button class="btn btn-primary" id="coinBtn" onclick="_coinExport()" ${pickedTotal ? '' : 'disabled'}>
          📦 โหลด${all?'ทั้งหมด':' '+escHtml(pickedLabel)} (${pickedTotal.toLocaleString()} ไฟล์)</button>
        <button class="btn" id="coinMoveBtn" style="border-color:var(--danger); color:var(--danger)" onclick="_coinExport(true)" ${pickedTotal ? '' : 'disabled'}
          title="zip แล้วลบต้นทางทุกเครื่องหลังส่งขึ้น server สำเร็จ (ถามยืนยันก่อน)">📤 ย้ายออกมา</button>
      </div>
      <div id="coinProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="coinMsg" style="color:var(--text-secondary)"></span>
          <span id="coinPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="coinBar" style="width:0%"></div></div>
      </div>
      <div style="font-size:11px; color:var(--text-dim); margin-top:8px">
        คลิกเลขด้านบนเพื่อเลือกว่าจะโหลดเลขไหน (เลือกหลายเลขได้) · ไฟล์ชื่อซ้ำข้ามเครื่องจะเติมชื่อเครื่องต่อท้ายให้
      </div>
    </div>`;
}

// 📦 โหลดไฟล์ .dat ใน check-coin เป็น zip — ทั้งหมด หรือเฉพาะเลขที่เลือก
function _coinExport(forceMove) {
  if (!_coinData) return;
  const picked = [..._coinPicked].sort(_coinCmp);
  if (!picked.length && _coinFilter) { toast('ยังไม่ได้เลือกเลข', 'error'); return; }
  const nums = picked.filter(k => k !== 'อื่นๆ');
  let pats, patsNot = false, tag;
  if (!picked.length) {
    pats = ['.dat']; tag = 'all';                                   // ทั้งหมด = ทุกไฟล์ .dat
  } else if (picked.includes('อื่นๆ')) {
    // 'อื่นๆ' = .dat ที่ไม่มี [เลข] → เอาไฟล์ที่ "ไม่ตรง" เลขไหนเลย (เลขที่ไม่ได้เลือก)
    const skip = Object.keys(_coinData.numTotal).filter(k => k !== 'อื่นๆ' && !_coinPicked.has(k));
    pats = skip.map(k => '[' + k + ']'); patsNot = true;
    tag = nums.length ? nums.join('_') + '_other' : 'other';
    if (!pats.length) { pats = ['.dat']; patsNot = false; }
  } else {
    pats = nums.map(k => '[' + k + ']');                           // [900] ไม่ชน [9000] เพราะมีวงเล็บปิด
    tag = nums.length <= 5 ? nums.join('_') : nums.length + 'nums_' + nums[nums.length - 1] + 'up';
  }
  const move = forceMove === true ? true : !!(document.getElementById('coinMove') || {}).checked;
  const label = 'check-coin_' + tag;
  return rfRunExport({
    mode: 'flat', key: '', move: move,
    subpath: 'check-coin', base: 'pes',
    scope: _coinScope,
    pats: pats, pats_not: patsNot,
    label: (move ? 'move_' : '') + label,
    fileName: (move ? 'move_' : '') + label + '.zip',
    confirmText: `⚠️ ย้ายไฟล์ ${picked.length ? picked.join(', ') : 'ทั้งหมด'} ใน pes/check-coin ออกจากเครื่องที่เลือก ?`,
    ui: { btn: forceMove === true ? 'coinMoveBtn' : 'coinBtn', prog: 'coinProg', msg: 'coinMsg', bar: 'coinBar', pct: 'coinPct' },
  });
}

async function openFolderDash(kind) {
  const cfg = FOLDER_DASH[kind];
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const allAgents = agentsData || [];
  if (_folderScope[kind] !== 'ALL' && !allAgents.some(a => a.agent_id === _folderScope[kind])) _folderScope[kind] = 'ALL';
  const agents = _folderScope[kind] === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === _folderScope[kind]);

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">${cfg.title}</h2>
      ${pcSelectHtml(_folderScope[kind], `_folderScope['${kind}']=this.value; ${cfg.reopen}()`)}
      <button class="btn btn-primary" onclick="${cfg.reopen}()">🔄 รีเฟรช</button>
    </div>
    ${dashLoaderHtml(agents)}`;

  if (!allAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }

  const perAgent = [];
  let total = 0, onlineCount = 0;
  const fdRes = await pMap(agents, a => countFolderOnAgent(a.agent_id, cfg.filesub || cfg.subpath, cfg.base, { recursive: cfg.recursive, exts: cfg.exts, count_only: cfg.count_only }), null, dlTick());
  agents.forEach((a, i) => {
    const name = a.name || a.hostname || a.agent_id;
    const ir = fdRes[i];
    if (ir && ir.error) {
      perAgent.push({ name, agentId: a.agent_id, error: ir.error });
    } else {
      onlineCount++;
      const cnt = (ir && typeof ir.total === 'number') ? ir.total : 0;
      total += cnt;
      perAgent.push({ name, agentId: a.agent_id, count: cnt, exists: ir ? ir.exists : undefined });
    }
  });
  dashLoaderStop(); renderFolderDash(kind, perAgent, agents.length, onlineCount, total);
}

// แผง "⚖️ แบ่งไฟล์ให้พอดี" — ใช้ร่วมกันระหว่าง dashboard โฟลเดอร์ปกติกับหน้า Backup
// (Backup แบ่ง main/input-id ไม่ใช่ตัว backup เอง จึงส่ง kind = 'lgrinput' มา)
function balPanelHtml(kind, perAgent) {
  const cfg = FOLDER_DASH[kind];
  const balSkip = balSkipSet(kind);
  const balAll = balPickable(perAgent);
  const balJoin = balAll.filter(p => !balSkip.has(p.agentId));
  const balTotal = balJoin.reduce((sum, p) => sum + p.count, 0);
  const balTarget = balJoin.length ? Math.floor(balTotal / balJoin.length) : 0;
  return `
    <div class="pick-panel" style="margin-top:14px; border:1px solid var(--accent)">
      <div class="pick-head">
        <span class="pick-title">⚖️ แบ่งไฟล์ ${escHtml(cfg.label)} ให้พอดี
          <span style="color:var(--text-dim); font-weight:400">— เกลี่ยให้เท่าๆ กัน <b>เฉพาะเครื่องที่ติ๊กไว้</b> (ย้ายข้ามเครื่องตรงๆ)</span></span>
        <button class="btn" onclick="balPickAll('${kind}', true)">ติ๊กทุกเครื่อง</button>
        <button class="btn" onclick="balPickAll('${kind}', false)">เอาออกทั้งหมด</button>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <span id="balHint" style="font-size:12px; color:var(--text-secondary)">
          ${balJoin.length >= 2
            ? ('เลือกไว้ <b>' + balJoin.length + '/' + balAll.length + '</b> เครื่อง · รวม ' + balTotal.toLocaleString()
               + ' ไฟล์ · เป้าหมาย ~<b>' + balTarget.toLocaleString() + '</b> ไฟล์/เครื่อง')
            : ('เลือกไว้ ' + balJoin.length + '/' + balAll.length + ' เครื่อง — ต้องติ๊กอย่างน้อย 2 เครื่อง')}
        </span>
        <button class="btn btn-primary" id="balBtn" onclick="runBalance('${kind}')" ${balJoin.length >= 2 && balTotal > 0 ? '' : 'disabled'}>
          ⚖️ แบ่งไฟล์ให้พอดี (${balJoin.length} เครื่อง)</button>
      </div>
      <div id="balProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="balMsg" style="color:var(--text-secondary)"></span>
          <span id="balPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="balBar" style="width:0%"></div></div>
      </div>
      <div style="font-size:11px; color:var(--text-dim); margin-top:8px">
        ย้ายจริง (ไม่ใช่ก๊อป) — เครื่องที่มีเยอะจะโอนไฟล์ให้เครื่องที่มีน้อย จนทุกเครื่องที่ติ๊กไว้เท่ากัน ·
        ติ๊กเครื่องออกได้ที่การ์ดด้านบน (เช่นเครื่องที่ไม่ได้รัน ${escHtml(cfg.base)}) เครื่องที่ไม่ติ๊กจะไม่ถูกแตะทั้งให้และรับ · จำไว้ให้ในเครื่องนี้
      </div>
    </div>`;
}

function renderFolderDash(kind, perAgent, totalMachines, onlineCount, total) {
  const cfg = FOLDER_DASH[kind];
  const content = document.getElementById('contentArea');
  _lastFolderDash = { kind, perAgent, totalMachines, onlineCount, total };
  const balSkip = balSkipSet(kind);
  const cards = perAgent.map(p => {
    if (p.error) {
      return `<div class="mid-card" data-name="${escHtml(p.name)}">
        <div class="mid-name">🖥️ ${escHtml(p.name)}</div>
        <div class="mid-count" style="color:var(--danger); font-size:15px">${escHtml(p.error)}</div></div>`;
    }
    if (p.exists === false) {
      return `<div class="mid-card" data-name="${escHtml(p.name)}">
        <div class="mid-name">🖥️ ${escHtml(p.name)}</div>
        <div class="mid-count" style="color:var(--warning); font-size:18px">—</div>
        <div class="mid-label">ไม่พบโฟลเดอร์ ${cfg.label}</div></div>`;
    }
    const c = p.count;
    const color = c === 0 ? 'var(--danger)' : (c < 100 ? 'var(--warning)' : 'var(--accent)');
    const badge = c === 0 ? '<div class="mid-badge zero">ว่าง</div>'
                : (c < 100 ? '<div class="mid-badge low">น้อย</div>' : '');
    // ติ๊ก = ร่วมแบ่งไฟล์ · ไม่ติ๊ก = ข้ามเครื่องนี้ไปเลย (เช่นเครื่องที่ไม่ได้รัน pes)
    const joins = !balSkip.has(p.agentId);
    return `<div class="mid-card" data-name="${escHtml(p.name)}" style="${joins ? '' : 'opacity:.45'}">
      <div class="mid-name">
        <input type="checkbox" ${joins ? 'checked' : ''} title="ติ๊ก = ให้เครื่องนี้ร่วมแบ่งไฟล์"
               onclick="balTogglePick('${kind}', '${escAttr(p.agentId)}')"
               style="width:auto; margin:0 6px 0 0; vertical-align:middle">🖥️ ${escHtml(p.name)}</div>
      <div class="mid-count" style="color:${color}">${c.toLocaleString()}</div>
      <div class="mid-label">ไฟล์ใน ${cfg.label}</div>
      ${badge}
    </div>`;
  }).join('');


  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">${cfg.title}</h2>
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาเครื่อง..." oninput="filterMidCards(this.value)">
      ${pcSelectHtml(_folderScope[kind], `_folderScope['${kind}']=this.value; ${cfg.reopen}()`)}
      <button class="btn btn-primary" onclick="${cfg.reopen}()">🔄 รีเฟรช</button>
    </div>
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องทั้งหมด</div><div class="stat-val">${totalMachines}</div></div>
      <div class="stat-tile"><div class="stat-label">ออนไลน์ (ตอบกลับ)</div><div class="stat-val" style="color:var(--success)">${onlineCount}</div></div>
      <div class="stat-tile"><div class="stat-label">${cfg.label} รวม</div><div class="stat-val" style="color:var(--accent)">${total.toLocaleString()}</div></div>
    </div>
    <div class="machine-grid">${cards}</div>
    <div id="midNoResult" style="display:none; text-align:center; padding:36px; color:var(--text-dim)">🔍 ไม่พบเครื่องที่ค้นหา</div>

    <div class="pick-panel" style="margin-top:18px">
      <div class="pick-head">
        <span class="pick-title">📦 โหลด ${escHtml(cfg.label)} ทั้งหมดเป็น .zip ไฟล์เดียว
          <span style="color:var(--text-dim); font-weight:400">— รวมจาก ${onlineCount} เครื่อง · ${total.toLocaleString()} ไฟล์</span></span>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer">
          <input type="checkbox" id="fdMove" style="width:auto">
          <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
        </label>
        <button class="btn btn-primary" id="fdBtn" onclick="fdExport('${kind}')" ${total ? '' : 'disabled'}>
          📦 โหลดทั้งหมด (${total.toLocaleString()} ไฟล์)</button>
        <button class="btn" id="fdMoveBtn" style="border-color:var(--danger); color:var(--danger)" onclick="fdExport('${kind}', true)" ${total ? '' : 'disabled'}
          title="zip ทั้งหมดแล้วลบต้นทางทุกเครื่องหลังส่งขึ้น server สำเร็จ (ถามยืนยันก่อน)">📤 ย้ายออกมาทั้งหมด</button>
      </div>
      <div id="fdProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="fdMsg" style="color:var(--text-secondary)"></span>
          <span id="fdPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="fdBar" style="width:0%"></div></div>
      </div>
      <div style="font-size:11px; color:var(--text-dim); margin-top:8px">
        ไฟล์ชื่อซ้ำกันข้ามเครื่องจะเติมชื่อเครื่องต่อท้ายให้ ไม่มีไฟล์หาย
      </div>
    </div>

    ${balPanelHtml(kind, perAgent)}

${cfg.moveTo ? `
    <div class="pick-panel" style="margin-top:14px; border:1px solid var(--accent)">
      <div class="pick-head">
        <span class="pick-title">➡️ โยกไฟล์ ${escHtml(cfg.label)} ไป <b>${escHtml(cfg.moveTo.label)}</b> ทุกเครื่อง
          <span style="color:var(--text-dim); font-weight:400">— ย้ายในเครื่องลูกเอง ไม่ผ่าน server ไม่กินเน็ต</span></span>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <span style="font-size:12px; color:var(--text-secondary)">
          ย้าย ${total.toLocaleString()} ไฟล์ จาก ${onlineCount} เครื่อง · ${escHtml(cfg.base)}/${escHtml(cfg.subpath)} → ${escHtml(cfg.base)}/${escHtml(cfg.moveTo.subpath)}</span>
        <button class="btn btn-primary" id="mvBtn" onclick="moveFolderAll('${kind}')" ${total ? '' : 'disabled'}>
          ➡️ โยกไป ${escHtml(cfg.moveTo.label)} (${total.toLocaleString()} ไฟล์)</button>
      </div>
      <div id="mvProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="mvMsg" style="color:var(--text-secondary)"></span>
          <span id="mvPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="mvBar" style="width:0%"></div></div>
      </div>
      <div style="font-size:11px; color:var(--text-dim); margin-top:8px">
        ไฟล์ชื่อซ้ำที่ปลายทางจะเติม __2 __3 ต่อท้ายให้ ไม่เขียนทับของเดิม · ทำตามเครื่องที่เลือกไว้ด้านบน
      </div>
    </div>` : ''}

    ${cfg.runbat ? `
    <div class="pick-panel" style="margin-top:14px; border:1px solid var(--warning)">
      <div class="pick-head">
        <span class="pick-title">▶️ รัน <b>${escHtml(cfg.runbat)}</b> ทุกเครื่อง
          <span style="color:var(--text-dim); font-weight:400">— สั่งเปิด/หยุด ${escHtml(cfg.runbat)} ในโฟลเดอร์ ${escHtml(cfg.base)} ของทุกเครื่อง (เหมือนดับเบิลคลิก)</span></span>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <span style="font-size:12px; color:var(--text-secondary)">รันบน ${totalMachines} เครื่อง (ทีละเครื่อง)</span>
        <span style="display:flex; gap:8px">
          <button class="btn" style="border-color:var(--danger); color:var(--danger)" id="rbStopBtn" onclick="runBatAll('${kind}', true)">⏹️ หยุดทุกเครื่อง</button>
          <button class="btn btn-primary" id="rbBtn" onclick="runBatAll('${kind}', false)">▶️ รัน ${escHtml(cfg.runbat)} ทุกเครื่อง</button>
        </span>
      </div>
      <div id="rbProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="rbProgMsg" style="color:var(--text-secondary)"></span>
          <span id="rbPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="rbBar" style="width:0%"></div></div>
      </div>
    </div>` : ''}
  `;
}

// ➡️ โยกไฟล์ทั้งโฟลเดอร์ไปอีกโฟลเดอร์ ในเครื่องลูกเอง (เช่น no-hero -> check-coin)
//    ทีละเครื่อง เพราะ mcReq ดัก request_sent แบบ once ยิงขนานแล้วจะชนกัน
async function moveFolderAll(kind) {
  const cfg = FOLDER_DASH[kind];
  if (!cfg || !cfg.moveTo) return;
  const all = agentsData || [];
  const scope = _folderScope[kind];
  const agents = scope === 'ALL' ? all : all.filter(a => a.agent_id === scope);
  if (!agents.length) { toast('ไม่มีเครื่องออนไลน์', 'error'); return; }
  if (!confirm(`➡️ โยกไฟล์ทั้งหมดใน ${cfg.base}/${cfg.subpath}\n`
    + `ไปไว้ที่ ${cfg.base}/${cfg.moveTo.subpath}\n\n`
    + `(${agents.length} เครื่อง) — เป็นการ "ย้าย" จริง โฟลเดอร์ ${cfg.label} จะว่างลง`)) return;

  const btn = document.getElementById('mvBtn');
  const prog = document.getElementById('mvProg');
  const bar = document.getElementById('mvBar');
  const msg = document.getElementById('mvMsg');
  const pct = document.getElementById('mvPct');
  if (btn) btn.disabled = true;
  if (prog) prog.style.display = 'block';
  const setP = (i, text) => {
    const p = Math.round(i / agents.length * 100);
    if (bar) bar.style.width = p + '%';
    if (pct) pct.textContent = p + '%';
    if (msg) msg.textContent = text;
  };

  let movedTotal = 0, ok = 0;
  const errs = [];
  for (let i = 0; i < agents.length; i++) {
    const a = agents[i];
    const nm = a.name || a.hostname || a.agent_id;
    setP(i, `[${i + 1}/${agents.length}] ${nm}`);
    const r = await mcReq(a.agent_id, 'request_move_folder', {
      from_sub: cfg.subpath, to_sub: cfg.moveTo.subpath, base_match: cfg.base,
    }, 300000);
    if (r && !r.error && r.success) {
      ok++; movedTotal += (r.moved || 0);
      if (r.failed) errs.push(`${nm}: ย้ายไม่ได้ ${r.failed} ไฟล์`);
    } else {
      errs.push(`${nm}: ${(r && r.error) || 'ไม่ตอบ'}`);
    }
  }
  setP(agents.length, `เสร็จ: ย้าย ${movedTotal.toLocaleString()} ไฟล์ จาก ${ok}/${agents.length} เครื่อง`);
  if (pct) pct.textContent = '100%';
  if (btn) btn.disabled = false;
  if (errs.length) alert('⚠️ มีเครื่องที่ไม่สำเร็จ:\n' + errs.slice(0, 8).join('\n'));
  else toast(`ย้ายแล้ว ${movedTotal.toLocaleString()} ไฟล์ ไป ${cfg.moveTo.label}`, 'success');
  setTimeout(() => openFolderDash(kind), 800);   // นับใหม่ให้เห็นผล
}

// ▶️ รัน/หยุด .bat (เช่น start.bat) ในโฟลเดอร์ dashboard ทุกเครื่อง (ทีละเครื่อง กัน request_sent ชนกัน)
async function runBatAll(kind, stop) {
  const cfg = FOLDER_DASH[kind];
  if (!cfg || !cfg.runbat) return;
  const agents = (agentsData || []);
  if (!agents.length) { toast('ไม่มีเครื่องออนไลน์', 'info'); return; }
  const verb = stop ? 'หยุด' : 'รัน';
  if (!confirm(`${stop ? '⏹️' : '▶️'} ${verb} ${cfg.runbat} ทุกเครื่อง (${agents.length} เครื่อง) ?`)) return;

  const btn = document.getElementById('rbBtn');
  const sbtn = document.getElementById('rbStopBtn');
  const prog = document.getElementById('rbProg');
  const bar = document.getElementById('rbBar');
  const msg = document.getElementById('rbProgMsg');
  const pct = document.getElementById('rbPct');
  if (btn) btn.disabled = true;
  if (sbtn) sbtn.disabled = true;
  if (prog) prog.style.display = 'block';
  const setP = (i, text) => {
    const p = Math.round(i / agents.length * 100);
    if (bar) bar.style.width = p + '%';
    if (pct) pct.textContent = p + '%';
    if (msg) msg.textContent = text;
  };

  let ok = 0, fail = 0;
  const errs = [];
  for (let i = 0; i < agents.length; i++) {
    const a = agents[i];
    const nm = a.name || a.hostname || a.agent_id;
    setP(i, `[${i + 1}/${agents.length}] ${nm}`);
    // start.bat อยู่ในโฟลเดอร์ subpath (เช่น bot-tiket/bot-tiket) ที่เดียวกับไฟล์ที่ส่งไป
    const runName = (cfg.subpath && cfg.subpath !== cfg.runbat) ? (cfg.subpath + '/' + cfg.runbat) : cfg.runbat;
    const r = await mcReq(a.agent_id, 'request_run_file',
      { sub: stop ? 'stop' : 'start', base_match: cfg.base, name: runName, hidden: false, force: true }, 60000);
    if (r && !r.error && (r.success || r.started || r.already_running || r.stopped)) ok++;
    else { fail++; errs.push(`${nm}: ${(r && r.error) || 'ไม่ตอบ'}`); }
  }
  setP(agents.length, `เสร็จ: สำเร็จ ${ok} · ล้มเหลว ${fail}`);
  if (pct) pct.textContent = '100%';
  if (btn) btn.disabled = false;
  if (sbtn) sbtn.disabled = false;
  if (fail) alert(`⚠️ ${verb} ${cfg.runbat} — ล้มเหลว ${fail} เครื่อง:\n` + errs.slice(0, 8).join('\n'));
  else toast(`✅ ${verb} ${cfg.runbat} ครบ ${ok} เครื่อง`, 'success');
}

// ⚖️ คำนวณแผนแบ่งไฟล์: ทุกเครื่องควรมีเท่าๆ กัน → moves [{from,to,count}]
let _lastFolderDash = null;

// ── เครื่องที่ "ไม่ร่วมแบ่งไฟล์" ของแต่ละ dashboard ───────────────────────
// เก็บเป็นรายการยกเว้น (ไม่ใช่รายการที่เลือก) เครื่องใหม่ที่เพิ่งต่อเข้ามาจะร่วมแบ่ง
// ให้เองโดยปริยาย ส่วนเครื่องที่ติ๊กออกไว้ (เช่นเครื่องที่ไม่ได้รัน pes) จะถูกจำไว้
let _balSkip = {};
try { _balSkip = JSON.parse(localStorage.getItem('balSkip') || '{}') || {}; } catch (e) { _balSkip = {}; }
function balSkipSet(kind) { return new Set(_balSkip[kind] || []); }
function balSaveSkip(kind, set) {
  _balSkip[kind] = [...set];
  try { localStorage.setItem('balSkip', JSON.stringify(_balSkip)); } catch (e) {}
}
function balTogglePick(kind, agentId) {
  const set = balSkipSet(kind);
  if (set.has(agentId)) set.delete(agentId); else set.add(agentId);
  balSaveSkip(kind, set);
  balRerender(kind);
}
function balPickAll(kind, on) {
  const d = _lastFolderDash;
  if (!d || d.kind !== kind) return;
  const set = on ? new Set() : new Set(balPickable(d.perAgent).map(p => p.agentId));
  balSaveSkip(kind, set);
  balRerender(kind);
}
// เครื่องที่ "แบ่งได้จริง" (ตอบกลับ มีโฟลเดอร์ นับไฟล์ได้)
function balPickable(perAgent) {
  return (perAgent || []).filter(p => p && !p.error && p.exists !== false
                                   && typeof p.count === 'number' && p.agentId);
}
function balRerender(kind) {
  const d = _lastFolderDash;
  if (!d || d.kind !== kind) return;
  // บางหน้า (เช่น Dashboard Backup) ไม่ได้วาดด้วย renderFolderDash — เรียกตัววาดของหน้านั้นแทน
  if (d.rerenderFn && typeof window[d.rerenderFn] === 'function') { window[d.rerenderFn](); return; }
  renderFolderDash(kind, d.perAgent, d.totalMachines, d.onlineCount, d.total);
}

function computeBalancePlan(perAgent, skip) {
  const skipSet = skip || new Set();
  // เอาเฉพาะเครื่องที่ติ๊กไว้ — เครื่องที่ติ๊กออกจะไม่ถูกแตะ ทั้งในฐานะผู้ให้และผู้รับ
  const live = balPickable(perAgent).filter(p => !skipSet.has(p.agentId));
  const n = live.length;
  if (n < 2) return { moves: [], live, target: 0, total: 0 };
  const total = live.reduce((s, p) => s + p.count, 0);
  const base = Math.floor(total / n);
  const rem = total - base * n;
  // เครื่องที่มีไฟล์เยอะกว่าได้เศษก่อน → ย้ายน้อยที่สุด
  const order = live.slice().sort((a, b) => b.count - a.count);
  const desired = new Map();
  order.forEach((p, idx) => desired.set(p, base + (idx < rem ? 1 : 0)));
  const givers = [], takers = [];
  live.forEach(p => {
    const d = p.count - desired.get(p);
    if (d > 0) givers.push({ p, left: d });
    else if (d < 0) takers.push({ p, need: -d });
  });
  const moves = [];
  let gi = 0, ti = 0;
  while (gi < givers.length && ti < takers.length) {
    const g = givers[gi], t = takers[ti];
    const c = Math.min(g.left, t.need);
    if (c > 0) moves.push({ fromId: g.p.agentId, fromName: g.p.name, toId: t.p.agentId, toName: t.p.name, count: c });
    g.left -= c; t.need -= c;
    if (g.left <= 0) gi++;
    if (t.need <= 0) ti++;
  }
  return { moves, live, target: base, rem, total };
}

async function runBalance(kind) {
  const cfg = FOLDER_DASH[kind];
  const dash = _lastFolderDash;
  if (!dash || dash.kind !== kind) { alert('ข้อมูลหมดอายุ กด 🔄 รีเฟรชก่อน'); return; }
  const skip = balSkipSet(kind);
  const plan = computeBalancePlan(dash.perAgent, skip);
  if (plan.live.length < 2) { alert('ต้องติ๊กเครื่องอย่างน้อย 2 เครื่องถึงจะแบ่งไฟล์ได้'); return; }
  if (!plan.moves.length) { alert('ไฟล์เฉลี่ยดีอยู่แล้ว ไม่ต้องแบ่ง 👍'); return; }
  const totalMove = plan.moves.reduce((s, m) => s + m.count, 0);
  if (!confirm(`จะเกลี่ยไฟล์ ${cfg.label} ให้เท่าๆ กัน\n` +
      `• เครื่องที่ติ๊กไว้: ${plan.live.length} เครื่อง (${plan.live.map(p => p.name).join(', ')})\n` +
      `• เป้าหมาย ~${plan.target.toLocaleString()} ไฟล์/เครื่อง\n` +
      `• ย้ายทั้งหมด ${totalMove.toLocaleString()} ไฟล์ (${plan.moves.length} รอบ)\n\n` +
      `⚠️ เป็นการ "ย้าย" จริง (ต้นทางจะลดลง) — เริ่มเลยไหม?`)) return;

  const btn = document.getElementById('balBtn');
  const prog = document.getElementById('balProg');
  const bar = document.getElementById('balBar');
  const msg = document.getElementById('balMsg');
  const pct = document.getElementById('balPct');
  if (btn) { btn.disabled = true; btn.textContent = '⏳ กำลังแบ่ง...'; }
  if (prog) prog.style.display = 'block';
  const setP = (i, text) => {
    const p = Math.round(i / plan.moves.length * 100);
    if (bar) bar.style.width = p + '%';
    if (pct) pct.textContent = p + '%';
    if (msg) msg.textContent = text;
  };
  setP(0, 'เริ่ม...');

  let okMoves = 0, movedFiles = 0;
  const errs = [];
  for (let i = 0; i < plan.moves.length; i++) {
    const m = plan.moves[i];
    const job = 'bal_' + Date.now().toString(36) + '_' + i;
    setP(i, `[${i + 1}/${plan.moves.length}] ${m.fromName} → ${m.toName} (${m.count} ไฟล์)`);
    // 1) ต้นทาง: zip N ไฟล์ อัปขึ้น server แล้วลบต้นทาง
    const pull = await mcReq(m.fromId, 'request_balance',
      { op: 'pull', job, count: m.count, base_match: cfg.base, subpath: cfg.filesub || cfg.subpath,
        recursive: !!cfg.recursive, exts: cfg.exts || [] }, 600000);
    if (pull.error || !pull.success) { errs.push(`${m.fromName}: ${pull.error || 'pull ล้มเหลว'}`); continue; }
    const moved = pull.moved || 0;
    if (!moved) continue;
    // 2) ปลายทาง: โหลด zip มาแตกลง input-id (retry กันไฟล์ค้างบน server)
    let push = { error: 'ยังไม่เริ่ม' };
    for (let k = 0; k < 3; k++) {
      push = await mcReq(m.toId, 'request_balance',
        { op: 'push', job, base_match: cfg.base, subpath: cfg.filesub || cfg.subpath }, 600000);
      if (push.success) break;
    }
    if (push.error || !push.success) {
      errs.push(`${m.toName}: รับไฟล์ไม่สำเร็จ (${push.error || '-'}) — ไฟล์พักไว้บน server 1 ชม. job=${job}`);
      continue;
    }
    okMoves++; movedFiles += (push.added || moved);
  }
  setP(plan.moves.length, `เสร็จ: ย้าย ${movedFiles.toLocaleString()} ไฟล์ (${okMoves}/${plan.moves.length} รอบ)`);
  if (pct) pct.textContent = '100%';
  if (errs.length) alert('⚠️ มีบางรอบไม่สำเร็จ:\n' + errs.slice(0, 8).join('\n'));
  else alert(`✅ แบ่งไฟล์เสร็จ! ย้าย ${movedFiles.toLocaleString()} ไฟล์ ทุกเครื่องเท่าๆ กันแล้ว`);
  // รีเฟรชนับใหม่ — บางชนิดไม่มีหน้าของตัวเอง (lgrinput อยู่ในหน้า Backup) ใช้ reopen ของ config
  setTimeout(() => { const f = window[cfg.reopen]; if (typeof f === 'function') f(); else openFolderDash(kind); }, 800);
}

function _safeZipName(name) {
  return String(name || 'export').replace(/[\\/:*?"<>|]+/g, '_').trim() || 'export';
}
function _agentNameById(agentId) {
  const a = (agentsData || []).find(x => x.agent_id === agentId);
  return a ? (a.name || a.hostname || a.agent_id) : String(agentId || 'pc');
}
function _syncMoveCheck(val, ids) {
  const on = !!val;
  (ids || []).forEach(id => { const el = document.getElementById(id); if (el) el.checked = on; });
}

// โหลดโฟลเดอร์แบนๆ (fast-random / input-id / backup) ของทุกเครื่องรวมเป็น zip เดียว
// forceMove=true มาจากปุ่ม "📤 ย้ายออกมาทั้งหมด" (ไม่สนช่องติ๊ก) — ปุ่ม "โหลดทั้งหมด" ดูจากช่องติ๊ก fdMove
function fdExport(kind, forceMove) {
  const cfg = FOLDER_DASH[kind];
  const move = forceMove === true ? true : !!(document.getElementById('fdMove') || {}).checked;
  const scope = _folderScope[kind];
  const isSingleRanger = (kind === 'rangerid' && scope && scope !== 'ALL');
  const pcName = isSingleRanger ? _agentNameById(scope) : '';
  const safePc = isSingleRanger ? _safeZipName(pcName) : '';
  // cfg.exts: rangerinput กรองเอาเฉพาะ .xml แม้โฟลเดอร์จะปนไฟล์อื่น/โฟลเดอร์ย่อย
  const pats_re = (cfg.exts || []).map(e => (e.startsWith('.') ? '\\' + e : '\\.' + e) + '$');
  return rfRunExport({
    mode: 'flat', key: '', move: move,
    subpath: cfg.filesub || cfg.subpath, base: cfg.base,
    scope: scope,
    pats_re: pats_re.length ? pats_re : undefined,
    label: isSingleRanger ? safePc : ((move ? 'move_' : '') + cfg.label),
    fileName: isSingleRanger ? (safePc + '.zip') : ((move ? 'move_' : '') + cfg.label + '.zip'),
    confirmText: isSingleRanger
      ? `⚠️ ย้ายไฟล์ทั้งหมดใน ${cfg.label} ออกจากเครื่อง ${pcName} ?`
      : `⚠️ ย้ายไฟล์ทั้งหมดใน ${cfg.label} ออกจากเครื่องที่เลือก ?`,
    ui: { btn: forceMove === true ? 'fdMoveBtn' : 'fdBtn', prog: 'fdProg', msg: 'fdMsg', bar: 'fdBar', pct: 'fdPct' },
  });
}

function filterMidCards(q) {
  q = (q || '').trim().toLowerCase();
  let shown = 0;
  document.querySelectorAll('.mid-card').forEach(card => {
    const match = !q || (card.dataset.name || '').toLowerCase().includes(q);
    card.style.display = match ? '' : 'none';
    if (match) shown++;
  });
  const nr = document.getElementById('midNoResult');
  if (nr) nr.style.display = shown === 0 ? '' : 'none';
}

// ═══════════════════════════════════════════════════════════
//  DASHBOARD LINE RANGER (นับ id ในโฟลเดอร์ main/backup-id รวมทุกเครื่อง)
//  ชื่อไฟล์: <ชื่อฮีโร่ต่อกันด้วย +>-<ชื่อไฟล์เดิม>.xml
//    kikoruU+-RB136_TK24_norandom408dd2d9_LINE_COCOS_PREF_KEY.xml → kikoruU
//    kikoru+Kafka+-RB136_..._LINE_COCOS_PREF_KEY.xml              → kikoru+Kafka (นับรวมเป็นชุดเดียว)
// ═══════════════════════════════════════════════════════════
const RANGER_MAIN_NAMES = ['Reno', 'hina', 'KafkaU', 'Kafka', 'kikoru', 'kikoruU'];
const RANGER_CFG = { subpath: 'backup-id', base: 'main', label: 'backup-id' };
let _rangerScope = 'ALL';
let _rgMoveChecked = false;

// โหลด/ย้ายไฟล์ใน backup-id เฉพาะเครื่องที่เลือก และตั้งชื่อ zip ตามชื่อเครื่อง
async function rgExportAgent(agentId, agentName, idx, forceMove) {
  const move = forceMove === true
    ? true
    : !!((document.getElementById('rgPcMove') || document.getElementById('fdMove') || {}).checked);
  const safePc = _safeZipName(agentName);
  const b1 = document.getElementById('rgPcBtn_' + idx);
  const b2 = document.getElementById('rgPcMoveBtn_' + idx);
  if (b1) b1.disabled = true;
  if (b2) b2.disabled = true;
  try {
    return await rfRunExport({
      mode: 'flat', key: '', move: move,
      subpath: RANGER_CFG.subpath, base: RANGER_CFG.base,
      scope: agentId,
      label: safePc,
      fileName: safePc + '.zip',
      confirmText: `⚠️ ย้ายไฟล์ทั้งหมดใน ${RANGER_CFG.label} ออกจากเครื่อง ${agentName} ?`,
      ui: {
        btn: forceMove === true ? ('rgPcMoveBtn_' + idx) : ('rgPcBtn_' + idx),
        prog: 'rgPcProg_' + idx, msg: 'rgPcMsg_' + idx, bar: 'rgPcBar_' + idx, pct: 'rgPcPct_' + idx,
      },
    });
  } finally {
    if (b1) b1.disabled = false;
    if (b2) b2.disabled = false;
  }
}

// นับ id ในโฟลเดอร์ main/backup-id ของเครื่องนั้น (ไม่ throw — คืน object เสมอ)
function countRangerOnAgent(agentId, by) {
  // wait=0 เดิม = ไม่มี timeout เลย เครื่องเดียวที่ค้างลากทั้งหน้าค้างตลอดชาติ
  // 90 วิ = พอให้โฟลเดอร์ใหญ่ๆ นับเสร็จ แต่เครื่องที่ตายไปแล้วหลุดออกเองได้
  return rpc(agentId, 'request_count_prefix_ids', {
    subpath: RANGER_CFG.subpath, base_match: RANGER_CFG.base,
    exts: ['.xml'], by: by || 'filename',
  }, 90000);
}

async function openRangerDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const allAgents = agentsData || [];
  if (_rangerScope !== 'ALL' && !allAgents.some(a => a.agent_id === _rangerScope)) _rangerScope = 'ALL';
  const agents = _rangerScope === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === _rangerScope);

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🏹 Dashboard Line Ranger — ${RANGER_CFG.label}</h2>
      ${pcSelectHtml(_rangerScope, '_rangerScope=this.value; openRangerDashboard()')}
      <button class="btn btn-primary" onclick="openRangerDashboard()">🔄 รีเฟรช</button>
    </div>
    ${dashLoaderHtml(agents)}`;

  if (!allAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }

  const comboTotals = {};
  let grandTotal = 0, matchedTotal = 0, onlineCount = 0, notFoundTotal = 0, loginFailedTotal = 0;
  const perAgent = [];

  // ถามพร้อมกันทีละ 8 เครื่อง — ของเดิมถามทีละเครื่อง 29 รอบ เครื่องที่ไม่ตอบ
  // กิน timeout 20 วิต่อตัว หน้าเลยค้างเป็นนาที
  // query 3 โฟลเดอร์ขนาน: backup-id (หลัก) + not-found + login-failed
  const rgRes = await pMap(agents, a => countRangerOnAgent(a.agent_id), null, dlTick());
  const nfRes = await pMap(agents, a => _rescanCountOnAgent(a.agent_id, 'not-found').catch(() => ({})), null);
  const lfRes = await pMap(agents, a => _rescanCountOnAgent(a.agent_id, 'login-failed').catch(() => ({})), null);
  agents.forEach((a, i) => {
    const name = a.name || a.hostname || a.agent_id;
    const res = rgRes[i];
    const nf = (nfRes[i] && nfRes[i].total_files) || 0;
    const lf = (lfRes[i] && lfRes[i].total_files) || 0;
    notFoundTotal += nf;
    loginFailedTotal += lf;
    if (!res || res.error) {
      perAgent.push({ name, agentId: a.agent_id, error: String((res && res.error) || 'ไม่ตอบกลับ'), nf, lf });
      return;
    }
    onlineCount++;
    grandTotal += res.total_files || 0;
    matchedTotal += res.matched_files || 0;
    perAgent.push({
      name, agentId: a.agent_id, total: res.total_files || 0, matched: res.matched_files || 0, exists: res.exists,
      nf: nf, lf: lf,
    });
    const combos = res.combos || {};
    for (const k in combos) comboTotals[k] = (comboTotals[k] || 0) + combos[k];
  });
  dashLoaderStop(); renderRangerDash(comboTotals, grandTotal, matchedTotal, perAgent, agents.length, onlineCount, notFoundTotal, loginFailedTotal);
}

function renderRangerDash(comboTotals, grandTotal, matchedTotal, perAgent, totalMachines, onlineCount, notFoundTotal, loginFailedTotal) {
  notFoundTotal = notFoundTotal || 0;
  loginFailedTotal = loginFailedTotal || 0;
  const content = document.getElementById('contentArea');
  _folderScope['rangerid'] = _rangerScope;   // ให้ปุ่มโหลด .zip (fdExport) ใช้เครื่องที่เลือกอยู่ชุดเดียวกัน

  // 1) combo (ตามที่อยู่ในชื่อไฟล์จริง) — kikoru+Kafka นับเป็นชุดเดียว ไม่แตกออก
  const combos = Object.keys(comboTotals)
    .map(k => ({ name: k, count: comboTotals[k] }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));

  // 2) รวมรายชื่อ — ชื่อเดียวกันที่อยู่คนละ combo เอามาบวกกัน (kikoru เดี่ยว + kikoru+Kafka)
  const nameTotals = {};
  const nameCombos = {};
  combos.forEach(c => {
    c.name.split('+').map(s => s.trim()).filter(Boolean).forEach(n => {
      nameTotals[n] = (nameTotals[n] || 0) + c.count;
      nameCombos[n] = (nameCombos[n] || 0) + 1;
    });
  });
  const names = Object.keys(nameTotals).map(n => ({
    name: n, count: nameTotals[n], combos: nameCombos[n],
    main: RANGER_MAIN_NAMES.some(m => m.toLowerCase() === n.toLowerCase()),
  })).sort((a, b) => (b.main - a.main) || b.count - a.count || a.name.localeCompare(b.name));

  const nameCards = names.length ? names.map(n => `
    <div class="hero-card rg-card with-img${n.main ? ' main-name' : ''}" data-name="${escHtml(n.name)}">
      ${heroImgs(n.name)}
      <div class="hero-name" title="${escHtml(n.name)}">${escHtml(n.name)}</div>
      <div class="hero-count">${n.count.toLocaleString()}</div>
      <div class="hero-sub">${n.combos} แบบ</div>
    </div>`).join('') : '<div class="empty-state" style="grid-column:1/-1"><div class="icon">📭</div><h3>ยังไม่พบชื่อฮีโร่ในไฟล์</h3></div>';

  const comboCards = combos.length ? combos.map(c => {
    const parts = c.name.split('+').filter(Boolean);
    return `<div class="hero-card rg-card with-img${parts.length > 1 ? ' combo' : ''}" data-name="${escHtml(c.name)}">
      ${heroImgs(c.name)}
      <div class="hero-name" title="${escHtml(c.name)}">${escHtml(c.name)}</div>
      <div class="hero-count">${c.count.toLocaleString()}</div>
      <div class="hero-sub">${parts.length > 1 ? parts.length + ' ชื่อ/ไฟล์' : 'ชื่อเดียว'}</div>
    </div>`;
  }).join('') : '<div class="empty-state" style="grid-column:1/-1"><div class="icon">📭</div><h3>ไม่พบไฟล์ที่มีชื่อฮีโร่</h3></div>';

  const agentRows = perAgent.map((p, idx) => {
    let right;
    if (p.error) {
      right = '<span style="color:var(--danger)">' + escHtml(p.error) + '</span>';
    } else if (p.exists === false) {
      right = '<span style="color:var(--warning)">ไม่พบโฟลเดอร์ ' + RANGER_CFG.label + '</span>';
    } else {
      right = '<span title="ไฟล์ที่มีชื่อฮีโร่"><b style="color:var(--success)">' + p.matched.toLocaleString() + '</b> id</span>'
            + '<span style="color:var(--text-dim); margin:0 10px">·</span>'
            + '<span style="color:var(--text-secondary)" title="ไฟล์ .xml ทั้งหมดใน ' + RANGER_CFG.label + '">🗂️ ทั้งหมด ' + p.total.toLocaleString() + ' ไฟล์</span>';
    }
    // nf/lf ติดท้ายเสมอถ้ามี > 0 (ให้เห็นเครื่องที่มีไฟล์ค้าง)
    if (p.nf > 0) right += '<span style="color:var(--text-dim); margin:0 8px">·</span><span style="color:var(--warning)" title="not-found - คลิก Re-scan not-found บน toolbar">⚠️ nf ' + p.nf.toLocaleString() + '</span>';
    if (p.lf > 0) right += '<span style="color:var(--text-dim); margin:0 8px">·</span><span style="color:var(--danger)" title="login-failed - คลิก Re-scan login-failed บน toolbar">❌ lf ' + p.lf.toLocaleString() + '</span>';
    const canExport = !p.error && p.exists !== false && p.total > 0 && p.agentId;
    const zipLabel = escHtml(_safeZipName(p.name) + '.zip');
    const btns = canExport
      ? '<span style="display:inline-flex; align-items:center; gap:6px; margin-right:12px">'
        + '<button class="btn" id="rgPcBtn_' + idx + '" style="padding:4px 10px; font-size:12px" '
        + 'onclick="rgExportAgent(\'' + escAttr(p.agentId) + '\', \'' + escAttr(p.name) + '\', ' + idx + ', false)" '
        + 'title="โหลดเฉพาะเครื่อง ' + escAttr(p.name) + ' เป็น ' + zipLabel + ' (ถ้าติ๊ก ย้ายออกมา จะลบต้นทางด้วย)">📦 โหลด</button>'
        + '<button class="btn" id="rgPcMoveBtn_' + idx + '" style="padding:4px 10px; font-size:12px; border-color:var(--danger); color:var(--danger)" '
        + 'onclick="rgExportAgent(\'' + escAttr(p.agentId) + '\', \'' + escAttr(p.name) + '\', ' + idx + ', true)" '
        + 'title="ย้ายไฟล์เฉพาะเครื่อง ' + escAttr(p.name) + ' ออกมาเป็น ' + zipLabel + ' (ลบต้นทางหลังโหลดสำเร็จ)">📤 ย้ายออก</button>'
        + '</span>'
      : '';
    const prog = canExport
      ? '<div id="rgPcProg_' + idx + '" style="display:none; width:100%">'
        + '<div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:4px">'
        + '<span id="rgPcMsg_' + idx + '" style="color:var(--text-secondary)"></span>'
        + '<span id="rgPcPct_' + idx + '" style="color:var(--accent); font-weight:700"></span>'
        + '</div><div class="progress-bar"><div class="progress-fill" id="rgPcBar_' + idx + '" style="width:0%"></div></div></div>'
      : '';
    return '<div class="agent-stat" style="flex-direction:column; align-items:stretch; gap:8px">'
      + '<div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap">'
      + '<span>🖥️ ' + escHtml(p.name) + '</span>'
      + '<span style="display:flex; align-items:center; flex-wrap:wrap; justify-content:flex-end">' + btns + '<span>' + right + '</span></span>'
      + '</div>' + prog + '</div>';
  }).join('');

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🏹 Dashboard Line Ranger</h2>
      ${pcSelectHtml(_rangerScope, '_rangerScope=this.value; openRangerDashboard()')}
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาชื่อ / combo..." oninput="filterRangerCards(this.value)">
      <button class="btn" style="background:#f39c12" onclick="openRescanPanel('not-found')" title="ย้าย not-found/*.xml กลับเข้า input-id">🔁 Re-scan not-found</button>
      <button class="btn" style="background:#e74c3c" onclick="openRescanPanel('login-failed')" title="ย้าย login-failed/*.xml กลับเข้า input-id">🔁 Re-scan login-failed</button>
      <button class="btn btn-primary" onclick="openRangerDashboard()">🔄 รีเฟรช</button>
    </div>
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องทั้งหมด</div><div class="stat-val">${totalMachines}</div></div>
      <div class="stat-tile"><div class="stat-label">ออนไลน์ (ตอบกลับ)</div><div class="stat-val" style="color:var(--success)">${onlineCount}</div></div>
      <div class="stat-tile"><div class="stat-label">ไฟล์ ${RANGER_CFG.label} รวม</div><div class="stat-val" style="color:var(--accent)">${grandTotal.toLocaleString()}</div></div>
      <div class="stat-tile"><div class="stat-label">id ที่มีชื่อฮีโร่</div><div class="stat-val" style="color:var(--success)">${matchedTotal.toLocaleString()}</div></div>
      <div class="stat-tile" onclick="openRescanPanel('not-found')" style="cursor:pointer" title="คลิกเพื่อ Re-scan"><div class="stat-label">ไม่เจอฮีโร่ (not-found)</div><div class="stat-val" style="color:var(--warning)">${notFoundTotal.toLocaleString()}</div></div>
      <div class="stat-tile" onclick="openRescanPanel('login-failed')" style="cursor:pointer" title="คลิกเพื่อ Re-scan"><div class="stat-label">login-failed</div><div class="stat-val" style="color:var(--danger)">${loginFailedTotal.toLocaleString()}</div></div>
      <div class="stat-tile"><div class="stat-label">จำนวนแบบ (combo)</div><div class="stat-val">${combos.length}</div></div>
    </div>
    <h3 style="margin:4px 0 12px; font-size:14px; color:var(--text-secondary)">รวมรายชื่อ — ทุกเครื่อง (ชื่อเดียวกันคนละ combo บวกรวมกัน)</h3>
    <div class="hero-grid big">${nameCards}</div>
    <h3 style="margin:24px 0 12px; font-size:14px; color:var(--text-secondary)">แยกตามไฟล์ (combo) — ไฟล์ที่มี 2 ชื่อจะนับเป็นชุดเดียว เช่น kikoru+Kafka</h3>
    <div class="hero-grid big">${comboCards}</div>
    <div id="rangerNoResult" style="display:none; text-align:center; padding:36px; color:var(--text-dim)">🔍 ไม่พบชื่อที่ค้นหา</div>

    <div class="pick-panel" style="margin-top:18px">
      <div class="pick-head">
        <span class="pick-title">📦 โหลด ${RANGER_CFG.label} ทั้งหมดเป็น .zip ไฟล์เดียว
          <span style="color:var(--text-dim); font-weight:400">— รวมจาก ${onlineCount} เครื่อง · ${grandTotal.toLocaleString()} ไฟล์ (ทุกชุดย่อย เก็บโครงโฟลเดอร์ไว้)</span></span>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer">
          <input type="checkbox" id="fdMove" ${_rgMoveChecked ? 'checked' : ''} onchange="_rgMoveChecked=this.checked; _syncMoveCheck(this.checked, ['rgPcMove'])" style="width:auto">
          <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
        </label>
        <button class="btn btn-primary" id="fdBtn" onclick="fdExport('rangerid')" ${grandTotal ? '' : 'disabled'}>
          📦 โหลดทั้งหมด (${grandTotal.toLocaleString()} ไฟล์)</button>
        <button class="btn" id="fdMoveBtn" style="border-color:var(--danger); color:var(--danger)" onclick="fdExport('rangerid', true)" ${grandTotal ? '' : 'disabled'}
          title="zip ทั้งหมดแล้วลบต้นทางทุกเครื่องหลังส่งขึ้น server สำเร็จ (ถามยืนยันก่อน)">📤 ย้ายออกมาทั้งหมด</button>
      </div>
      <div id="fdProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="fdMsg" style="color:var(--text-secondary)"></span>
          <span id="fdPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="fdBar" style="width:0%"></div></div>
      </div>
    </div>

    <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px; margin:24px 0 12px">
      <h3 style="margin:0; font-size:14px; color:var(--text-secondary)">รายเครื่อง — ${RANGER_CFG.label} <span style="color:var(--text-dim); font-weight:400">(โหลดเฉพาะเครื่องจะได้ไฟล์ <code>ชื่อเครื่อง.zip</code>)</span></h3>
      <label style="display:flex; align-items:center; gap:8px; font-size:12px; cursor:pointer">
        <input type="checkbox" id="rgPcMove" ${_rgMoveChecked ? 'checked' : ''} onchange="_rgMoveChecked=this.checked; _syncMoveCheck(this.checked, ['fdMove'])" style="width:auto">
        <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
      </label>
    </div>
    <div class="agent-stats">${agentRows}</div>
  `;
}

// ═══════════════════════════════════════════════════════════
//  RE-SCAN PANEL — ย้าย not-found / login-failed กลับเข้า input-id เพื่อลองใหม่
//  ติ๊กเครื่อง + กด 1 ปุ่ม = ย้ายขนานทุกเครื่องที่ติ๊ก
// ═══════════════════════════════════════════════════════════
let _rescanData = [];   // [{agent_id, name, nf_count, lf_count, checked}]
let _rescanMode = 'not-found';   // 'not-found' | 'login-failed' - which column the panel focuses on

function _rescanCountOnAgent(agentId, subpath) {
  // นับ .xml ในโฟลเดอร์ย่อย - ใช้ count_prefix_ids ตัวเดียวกับ ranger dashboard
  return rpc(agentId, 'request_count_prefix_ids', {
    subpath: subpath, base_match: RANGER_CFG.base,
    exts: ['.xml'], by: 'filename',
  }, 60000);
}

async function openRescanPanel(mode) {
  _rescanMode = (mode === 'login-failed') ? 'login-failed' : 'not-found';
  const content = document.getElementById('contentArea');
  const agents = (agentsData || []).filter(a => a && a.agent_id);
  console.log('[rescan] open', _rescanMode, 'agents=', agents.length);
  if (!agents.length) { toast('ไม่พบ agent online', 'error'); return; }

  const title = _rescanMode === 'login-failed'
    ? '🔁 Re-scan login-failed → input-id'
    : '🔁 Re-scan not-found → input-id';
  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">${title}</h2>
      <button class="btn" onclick="openRescanPanel('not-found')" ${_rescanMode==='not-found'?'style="background:#f39c12"':''}>not-found</button>
      <button class="btn" onclick="openRescanPanel('login-failed')" ${_rescanMode==='login-failed'?'style="background:#e74c3c"':''}>login-failed</button>
      <button class="btn" onclick="openRangerDashboard()">← กลับ Dashboard</button>
    </div>
    <div id="rescanLoader" style="padding:20px">
      <div style="color:#aaa; margin-bottom:10px; display:flex; justify-content:space-between">
        <span id="rescanLoadMsg">⏳ กำลังนับไฟล์ทุกเครื่อง...</span>
        <span id="rescanLoadPct" style="color:#3498db; font-weight:700">0 / ${agents.length}</span>
      </div>
      <div style="height:8px; background:#2a2a2a; border-radius:4px; overflow:hidden">
        <div id="rescanLoadBar" style="height:100%; width:0%; background:linear-gradient(90deg, #3498db, #2ecc71); transition:width 0.2s"></div>
      </div>
    </div>
    <div id="rescanBody"></div>
  `;

  // นับโฟลเดอร์เดียวตาม mode ปัจจุบัน - pMap ให้ concurrency 8 + ไม่ค้าง
  const sub = _rescanMode;   // 'not-found' or 'login-failed'
  let done = 0;
  const updateBar = () => {
    const pct = Math.round(done / agents.length * 100);
    const bar = document.getElementById('rescanLoadBar');
    const txt = document.getElementById('rescanLoadPct');
    const msg = document.getElementById('rescanLoadMsg');
    if (bar) bar.style.width = pct + '%';
    if (txt) txt.textContent = done + ' / ' + agents.length + ' (' + pct + '%)';
    if (msg) msg.textContent = done === agents.length ? '✅ นับเสร็จ - render...' : '⏳ กำลังนับไฟล์...';
  };
  const counts = await pMap(agents,
    a => _rescanCountOnAgent(a.agent_id, sub).catch(() => ({})),
    8,
    () => { done++; updateBar(); }
  );
  _rescanData = agents.map((a, i) => {
    const r = counts[i] || {};
    const count = (r && r.total_files) || 0;
    return {
      agent_id: a.agent_id,
      name: a.name || a.hostname || a.agent_id,
      count: count,
      exists: !!(r && r.exists),
      checked: count > 0,
    };
  });
  renderRescanPanel();
}

function renderRescanPanel() {
  const body = document.getElementById('rescanBody');
  const loader = document.getElementById('rescanLoader');
  console.log('[rescan] renderRescanPanel', _rescanData.length, 'agents');
  if (loader) loader.style.display = 'none';
  if (!body) { console.warn('[rescan] body element missing'); return; }
  body.style.display = 'block';

  const total = _rescanData.reduce((s, r) => s + r.count, 0);
  const tickedCount = _rescanData.filter(r => r.checked).length;
  const tickedFiles = _rescanData.filter(r => r.checked).reduce((s, r) => s + r.count, 0);
  const label = _rescanMode === 'login-failed' ? 'login-failed' : 'not-found';
  const color = _rescanMode === 'login-failed' ? '#e74c3c' : '#f39c12';
  const btnBg = color;
  const dimColor = '#777';

  const rows = _rescanData.map((r, i) => `
    <div style="display:flex; align-items:center; gap:12px; padding:10px 14px; border-bottom:1px solid #2a2a2a; background:${i%2===0?'#1a1a1a':'#1f1f1f'}; color:#eee">
      <input type="checkbox" ${r.checked ? 'checked' : ''} onchange="_rescanData[${i}].checked=this.checked; renderRescanPanel()" style="width:18px; height:18px; cursor:pointer">
      <b style="flex:1; color:#eee">🖥️ ${escHtml(r.name)}</b>
      <span style="color:${r.count ? color : dimColor}; font-weight:700; min-width:60px; text-align:right; font-size:15px">${r.count}</span>
      <span style="color:${dimColor}; font-size:12px; min-width:50px">ไฟล์</span>
    </div>`).join('');

  body.innerHTML = `
    <div style="display:grid; grid-template-columns:repeat(4, 1fr); gap:12px; margin:16px 0">
      <div style="background:#1a1a1a; border:1px solid #2a2a2a; border-radius:8px; padding:14px"><div style="color:${dimColor}; font-size:12px; text-transform:uppercase">เครื่องทั้งหมด</div><div style="font-size:24px; font-weight:700; color:#eee">${_rescanData.length}</div></div>
      <div style="background:#1a1a1a; border:1px solid #2a2a2a; border-radius:8px; padding:14px"><div style="color:${dimColor}; font-size:12px; text-transform:uppercase">ติ๊กไว้</div><div style="font-size:24px; font-weight:700; color:#3498db">${tickedCount}</div></div>
      <div style="background:#1a1a1a; border:1px solid #2a2a2a; border-radius:8px; padding:14px"><div style="color:${dimColor}; font-size:12px; text-transform:uppercase">${escHtml(label)} รวม</div><div style="font-size:24px; font-weight:700; color:${color}">${total.toLocaleString()}</div></div>
      <div style="background:#1a1a1a; border:1px solid #2a2a2a; border-radius:8px; padding:14px"><div style="color:${dimColor}; font-size:12px; text-transform:uppercase">จะย้าย (ติ๊ก)</div><div style="font-size:24px; font-weight:700; color:#3498db">${tickedFiles.toLocaleString()}</div></div>
    </div>

    <div style="display:flex; align-items:center; gap:10px; padding:14px; background:#1a1a1a; border:1px solid #2a2a2a; border-radius:8px; margin-bottom:12px; flex-wrap:wrap">
      <span style="flex:1; color:#eee; font-weight:600">🔁 ย้าย ${escHtml(label)}/*.xml → input-id/ ของเครื่องที่ติ๊ก</span>
      <button onclick="_rescanToggleAll(true)" style="padding:6px 12px; background:#333; color:#eee; border:none; border-radius:6px; cursor:pointer">ติ๊กทุกเครื่อง</button>
      <button onclick="_rescanToggleAll(false)" style="padding:6px 12px; background:#333; color:#eee; border:none; border-radius:6px; cursor:pointer">เอาออกทั้งหมด</button>
      <button onclick="runRescan('${_rescanMode}')" ${tickedFiles ? '' : 'disabled'} style="padding:8px 16px; background:${btnBg}; color:#fff; border:none; border-radius:6px; font-weight:700; cursor:pointer; ${tickedFiles ? '' : 'opacity:0.4; cursor:not-allowed'}">
        🔁 Re-scan ${escHtml(label)} (${tickedCount} เครื่อง · ${tickedFiles.toLocaleString()} ไฟล์)
      </button>
    </div>

    <div style="background:#1a1a1a; border:1px solid #2a2a2a; border-radius:8px; overflow:hidden">
      <div style="display:flex; align-items:center; gap:12px; padding:10px 14px; background:#252525; font-size:12px; color:${dimColor}; text-transform:uppercase; letter-spacing:0.5px">
        <span style="width:18px"></span>
        <span style="flex:1">เครื่อง (${_rescanData.length} ตัว)</span>
        <span style="min-width:120px; text-align:right">${escHtml(label)} (.xml)</span>
      </div>
      ${rows || '<div style="padding:20px; text-align:center; color:' + dimColor + '">ไม่มี agent ออนไลน์</div>'}
    </div>
  `;
}

function _rescanToggleAll(v) {
  _rescanData.forEach(r => r.checked = v);
  renderRescanPanel();
}

async function runRescan(fromFolder) {
  const picked = _rescanData.filter(r => r.checked && r.count > 0);
  if (!picked.length) { toast('ไม่มีเครื่องที่ติ๊ก (หรือไม่มีไฟล์ใน ' + fromFolder + ')', 'error'); return; }
  const total = picked.reduce((s, r) => s + r.count, 0);
  if (!confirm(`🔁 ย้ายไฟล์ .xml จาก ${fromFolder}/ -> input-id/\n\n` +
               `${picked.length} เครื่อง · รวม ${total.toLocaleString()} ไฟล์\n\n` +
               `ไฟล์จะหายไปจาก ${fromFolder}/ และเพิ่มในคิว input-id/\nบอทรอบถัดไปจะหยิบมาลองใหม่`)) return;

  // แสดง progress bar แทน body
  const body = document.getElementById('rescanBody');
  if (body) body.innerHTML = `
    <div style="padding:20px; background:#1a1a1a; border:1px solid #2a2a2a; border-radius:8px; margin-top:10px">
      <div style="display:flex; justify-content:space-between; color:#eee; margin-bottom:10px">
        <span id="rescanRunMsg">⏳ กำลังย้ายไฟล์...</span>
        <span id="rescanRunPct" style="color:#3498db; font-weight:700">0 / ${picked.length}</span>
      </div>
      <div style="height:10px; background:#2a2a2a; border-radius:5px; overflow:hidden">
        <div id="rescanRunBar" style="height:100%; width:0%; background:linear-gradient(90deg, #f39c12, #e74c3c); transition:width 0.2s"></div>
      </div>
      <div id="rescanRunLog" style="margin-top:12px; max-height:200px; overflow-y:auto; font-size:12px; color:#aaa; font-family:monospace"></div>
    </div>
  `;

  const t0 = Date.now();
  let done = 0, totalMoved = 0, okCount = 0;
  const updateRunBar = () => {
    const pct = Math.round(done / picked.length * 100);
    const bar = document.getElementById('rescanRunBar');
    const txt = document.getElementById('rescanRunPct');
    const msg = document.getElementById('rescanRunMsg');
    if (bar) bar.style.width = pct + '%';
    if (txt) txt.textContent = done + ' / ' + picked.length + ' (' + pct + '%)';
    if (msg) msg.textContent = done === picked.length ? '✅ ย้ายเสร็จ' : `⏳ กำลังย้าย... (${totalMoved} ไฟล์แล้ว)`;
  };
  const appendLog = (html) => {
    const el = document.getElementById('rescanRunLog');
    if (el) { el.innerHTML += html + '<br>'; el.scrollTop = el.scrollHeight; }
  };

  const results = await Promise.allSettled(picked.map(r =>
    mcReq(r.agent_id, 'request_move_folder', {
      from_sub: fromFolder, to_sub: 'input-id', base_match: RANGER_CFG.base
    }, 90000).then(res => {
      done++;
      if (res && res.error) {
        appendLog(`<span style="color:#e74c3c">❌ ${escHtml(r.name)}: ${escHtml(res.error)}</span>`);
        updateRunBar();
        return 0;
      }
      const moved = res.moved || 0;
      totalMoved += moved;
      okCount++;
      appendLog(`<span style="color:#2ecc71">🔁 ${escHtml(r.name)}: ย้าย ${moved} ไฟล์</span>`);
      updateRunBar();
      bcLog(`🔁 <b>${escHtml(r.name)}</b> → ย้าย ${moved} ไฟล์เข้า input-id`, false);
      return moved;
    }).catch(e => {
      done++;
      appendLog(`<span style="color:#e74c3c">❌ ${escHtml(r.name)}: ${escHtml(String(e.message || e))}</span>`);
      updateRunBar();
      bcLog(`❌ <b>${escHtml(r.name)}</b> → ${escHtml(String(e.message || e))}`, true);
      return 0;
    })
  ));
  const dt = ((Date.now() - t0) / 1000).toFixed(1);
  toast(`Re-scan เสร็จ: ย้าย ${totalMoved.toLocaleString()}/${total.toLocaleString()} ไฟล์ (${okCount}/${picked.length} เครื่อง, ${dt}s)`,
        okCount === picked.length ? 'success' : 'error');
  // refresh counts หลัง 2s
  setTimeout(() => openRescanPanel(_rescanMode), 2000);
}

// ═══════════════════════════════════════════════════════════
//  DASHBOARD BACKUP — โชว์ข้างในโฟลเดอร์ main/backup เหมือน PES (นับไฟล์ .xml ตามชื่อฮีโร่)
//  กดการ์ด = ดูรายเครื่อง + โหลดไฟล์ (ใช้ rfOpenDetail src='backup')
// ═══════════════════════════════════════════════════════════
const BACKUP_CFG = { subpath: 'backup', base: 'main', label: 'backup' };
let _backupScope = 'ALL';
let _backupCache = null;

// นับไฟล์ .xml ในโฟลเดอร์ main/backup ของเครื่องนั้น ตามชื่อฮีโร่หน้าไฟล์ (ไม่ throw — คืน object เสมอ)
function countBackupOnAgent(agentId) {
  return rpc(agentId, 'request_count_prefix_ids', {
    subpath: BACKUP_CFG.subpath, base_match: BACKUP_CFG.base,
    exts: ['.xml'], by: 'filename',
  }, 0);
}

async function openBackupRich() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const allAgents = agentsData || [];
  if (_backupScope !== 'ALL' && !allAgents.some(a => a.agent_id === _backupScope)) _backupScope = 'ALL';
  const agents = _backupScope === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === _backupScope);

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🗄️ Dashboard Backup — ไฟล์ .xml ในโฟลเดอร์ ${BACKUP_CFG.label}</h2>
      ${pcSelectHtml(_backupScope, '_backupScope=this.value; openBackupRich()')}
      <button class="btn btn-primary" onclick="openBackupRich()">🔄 รีเฟรช</button>
    </div>
    ${dashLoaderHtml(agents)}`;

  if (!allAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }

  const comboTotals = {};
  const perAgent = [];
  let grandTotal = 0, matchedTotal = 0, onlineCount = 0;

  // ถามพร้อมกันทีละ 8 เครื่อง และยิง backup + input-id ของเครื่องเดียวกันคู่กันไปเลย
  const bkRes = await pMap(agents, a => Promise.all([
    countBackupOnAgent(a.agent_id),
    countFolderOnAgent(a.agent_id, 'input-id', 'main'),
  ]), null, dlTick(v => !!(v && v[0] && !v[0].error)));
  agents.forEach((a, i) => {
    const name = a.name || a.hostname || a.agent_id;
    const [res, ir] = bkRes[i] || [];
    if (!res || res.error) { perAgent.push({ name, agentId: a.agent_id, error: String((res && res.error) || 'ไม่ตอบกลับ') }); return; }
    onlineCount++;
    grandTotal += res.total_files || 0;
    matchedTotal += res.matched_files || 0;
    const combos = res.combos || {};
    for (const k in combos) comboTotals[k] = (comboTotals[k] || 0) + combos[k];
    perAgent.push({
      name, agentId: a.agent_id,
      total: res.total_files || 0, matched: res.matched_files || 0, exists: res.exists,
      inputId: (ir && typeof ir.total === 'number') ? ir.total : null,
      inputExists: ir ? ir.exists : undefined,
      byGroup: { [BACKUP_CFG.label]: combos },   // เก็บ combo รายเครื่องไว้ให้หน้ารายละเอียดแจกแจง
    });
  });
  // cache สำหรับกดการ์ดดูรายละเอียด (โครงเดียวกับ _rfCache — ใช้ชุดเดียวชื่อ 'backup')
  _backupCache = {
    groupCombos: { [BACKUP_CFG.label]: comboTotals },
    groupFiles: { [BACKUP_CFG.label]: grandTotal },
    perAgent,
  };
  _backupRenderArgs = [comboTotals, grandTotal, matchedTotal, perAgent, agents.length, onlineCount];
  dashLoaderStop(); renderBackupDash(...(_backupRenderArgs));
}

// วาดหน้า Backup ใหม่จากข้อมูลเดิม (ใช้ตอนติ๊กเลือกเครื่องสำหรับแบ่ง input-id)
let _backupRenderArgs = null;
function rerenderBackupDash() { if (_backupRenderArgs) renderBackupDash(...(_backupRenderArgs)); }

function renderBackupDash(comboTotals, grandTotal, matchedTotal, perAgent, totalMachines, onlineCount) {
  const content = document.getElementById('contentArea');
  _folderScope['backup'] = _backupScope;   // ให้ปุ่มโหลด .zip (fdExport) ใช้ scope เดียวกัน

  // combo ตามที่อยู่ในชื่อไฟล์จริง (kikoru+Kafka นับเป็นชุดเดียว)
  const combos = Object.keys(comboTotals)
    .map(k => ({ name: k, count: comboTotals[k] }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));

  // รวมรายชื่อ — ชื่อเดียวกันคนละ combo บวกกัน
  const nameTotals = {}, nameCombos = {};
  combos.forEach(c => c.name.split('+').map(s => s.trim()).filter(Boolean).forEach(n => {
    nameTotals[n] = (nameTotals[n] || 0) + c.count;
    nameCombos[n] = (nameCombos[n] || 0) + 1;
  }));
  const names = Object.keys(nameTotals).map(n => ({ name: n, count: nameTotals[n], combos: nameCombos[n] }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));

  const nameCards = names.length ? names.map(n => `
    <div class="hero-card rg-card with-img clickable" data-name="${escHtml(n.name)}"
         onclick="rfOpenDetail('name', '${escAttr(n.name)}', 'backup')" title="กดดูรายเครื่อง + โหลดไฟล์">
      ${heroImgs(n.name)}
      <div class="hero-name" title="${escHtml(n.name)}">${escHtml(n.name)}</div>
      <div class="hero-count">${n.count.toLocaleString()}</div>
      <div class="hero-sub">${n.combos} แบบ</div>
    </div>`).join('') : '<div class="empty-state" style="grid-column:1/-1"><div class="icon">📭</div><h3>ยังไม่พบชื่อฮีโร่ในไฟล์ .xml</h3></div>';

  const comboCards = combos.length ? combos.map(c => {
    const parts = c.name.split('+').filter(Boolean);
    return `<div class="hero-card rg-card with-img clickable${parts.length > 1 ? ' combo' : ''}" data-name="${escHtml(c.name)}"
      onclick="rfOpenDetail('combo', '${escAttr(c.name)}', 'backup')" title="กดดูรายเครื่อง + โหลดไฟล์">
      ${heroImgs(c.name)}
      <div class="hero-name" title="${escHtml(c.name)}">${escHtml(c.name)}</div>
      <div class="hero-count">${c.count.toLocaleString()}</div>
      <div class="hero-sub">${parts.length > 1 ? parts.length + ' ชื่อ/ไฟล์' : 'ชื่อเดียว'}</div>
    </div>`;
  }).join('') : '<div class="empty-state" style="grid-column:1/-1"><div class="icon">📭</div><h3>ไม่พบไฟล์ .xml ที่มีชื่อฮีโร่</h3></div>';

  // ── input-id (main/input-id) ของแต่ละเครื่อง: ใช้ config 'lgrinput' ร่วมกับกลไกแบ่งไฟล์ ──
  const inputPerAgent = perAgent.map(p => ({
    name: p.name, agentId: p.agentId,
    error: p.error,
    exists: p.inputExists,
    count: (typeof p.inputId === 'number') ? p.inputId : undefined,
  }));
  const inputTotal = inputPerAgent.reduce((s2, p) => s2 + (p.count || 0), 0);
  _lastFolderDash = { kind: 'lgrinput', perAgent: inputPerAgent, totalMachines, onlineCount,
                      total: inputTotal, rerenderFn: 'rerenderBackupDash' };
  _folderScope['lgrinput'] = _backupScope;
  const inputSkip = balSkipSet('lgrinput');

  const agentRows = perAgent.map(p => {
    let right;
    if (p.error) {
      right = '<span style="color:var(--danger)">' + escHtml(p.error) + '</span>';
    } else if (p.exists === false) {
      right = '<span style="color:var(--warning)">ไม่พบโฟลเดอร์ ' + BACKUP_CFG.label + '</span>';
    } else {
      right = '<span title="ไฟล์ .xml ที่มีชื่อฮีโร่"><b style="color:var(--success)">' + (p.matched || 0).toLocaleString() + '</b> มีชื่อฮีโร่</span>'
            + '<span style="color:var(--text-dim); margin:0 10px">·</span>'
            + '<span style="color:var(--text-secondary)" title="ไฟล์ .xml ทั้งหมดในโฟลเดอร์ ' + BACKUP_CFG.label + '">🗂️ <b>' + (p.total || 0).toLocaleString() + '</b> ไฟล์ .xml</span>';
    }
    // input-id ต่อท้ายทุกแถว (รวมแถวที่ backup พัง — input-id อาจยังอ่านได้)
    const inTxt = p.inputExists === false
      ? '<span style="color:var(--warning)">ไม่พบ input-id</span>'
      : (typeof p.inputId === 'number'
          ? '<b style="color:var(--accent)">' + p.inputId.toLocaleString() + '</b> ไฟล์'
          : '<span style="color:var(--text-dim)">-</span>');
    right += '<span style="color:var(--text-dim); margin:0 10px">·</span>'
           + '<span title="ไฟล์ที่เหลือในโฟลเดอร์ main/input-id">📥 input-id: ' + inTxt + '</span>';

    // ติ๊ก = ให้เครื่องนี้ร่วมแบ่ง input-id (เครื่องที่ไม่ได้รัน Line Ranger ก็ติ๊กออกได้)
    const joins = !inputSkip.has(p.agentId);
    const chk = p.agentId
      ? '<input type="checkbox" ' + (joins ? 'checked' : '') + ' title="ติ๊ก = ให้เครื่องนี้ร่วมแบ่ง input-id"'
        + ' onclick="balTogglePick(\'lgrinput\', \'' + escAttr(p.agentId) + '\')"'
        + ' style="width:auto; margin:0 7px 0 0; vertical-align:middle">'
      : '';
    return '<div class="agent-stat" style="' + (joins ? '' : 'opacity:.5') + '">'
         + '<span>' + chk + '🖥️ ' + escHtml(p.name) + '</span><span>' + right + '</span></div>';
  }).join('');

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🗄️ Dashboard Backup</h2>
      ${pcSelectHtml(_backupScope, '_backupScope=this.value; openBackupRich()')}
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาชื่อ / combo..." oninput="filterRangerCards(this.value)">
      <button class="btn btn-primary" onclick="openBackupRich()">🔄 รีเฟรช</button>
    </div>
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องทั้งหมด</div><div class="stat-val">${totalMachines}</div></div>
      <div class="stat-tile"><div class="stat-label">ออนไลน์ (ตอบกลับ)</div><div class="stat-val" style="color:var(--success)">${onlineCount}</div></div>
      <div class="stat-tile"><div class="stat-label">ไฟล์ .xml ใน backup รวม</div><div class="stat-val" style="color:var(--accent)">${grandTotal.toLocaleString()}</div></div>
      <div class="stat-tile"><div class="stat-label">.xml ที่มีชื่อฮีโร่</div><div class="stat-val" style="color:var(--success)">${matchedTotal.toLocaleString()}</div></div>
      <div class="stat-tile"><div class="stat-label">จำนวนแบบ (combo)</div><div class="stat-val">${combos.length}</div></div>
      <div class="stat-tile"><div class="stat-label">input-id เหลือรวม</div><div class="stat-val" style="color:var(--accent)">${inputTotal.toLocaleString()}</div></div>
    </div>
    <h3 style="margin:4px 0 12px; font-size:14px; color:var(--text-secondary)">รวมรายชื่อ — ทุกเครื่อง <span style="color:var(--text-dim); font-weight:400">(กดชื่อเพื่อดูรายเครื่อง + โหลดไฟล์)</span></h3>
    <div class="hero-grid big">${nameCards}</div>
    <h3 style="margin:24px 0 12px; font-size:14px; color:var(--text-secondary)">แยกตามไฟล์ (combo) — ไฟล์ที่มี 2 ชื่อนับเป็นชุดเดียว</h3>
    <div class="hero-grid big">${comboCards}</div>
    <div id="rangerNoResult" style="display:none; text-align:center; padding:36px; color:var(--text-dim)">🔍 ไม่พบชื่อที่ค้นหา</div>

    <div class="pick-panel" style="margin-top:18px">
      <div class="pick-head">
        <span class="pick-title">📦 โหลดไฟล์ .xml ใน backup ทั้งหมดเป็น .zip ไฟล์เดียว
          <span style="color:var(--text-dim); font-weight:400">— รวมจาก ${onlineCount} เครื่อง · ${grandTotal.toLocaleString()} ไฟล์</span></span>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer">
          <input type="checkbox" id="fdMove" style="width:auto">
          <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
        </label>
        <button class="btn btn-primary" id="fdBtn" onclick="fdExport('backup')" ${grandTotal ? '' : 'disabled'}>
          📦 โหลดทั้งหมด (${grandTotal.toLocaleString()} ไฟล์)</button>
      </div>
      <div id="fdProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="fdMsg" style="color:var(--text-secondary)"></span>
          <span id="fdPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="fdBar" style="width:0%"></div></div>
      </div>
    </div>

    ${balPanelHtml('lgrinput', inputPerAgent)}

    <h3 style="margin:24px 0 12px; font-size:14px; color:var(--text-secondary)">รายเครื่อง — ไฟล์ .xml ใน ${BACKUP_CFG.label} + input-id ที่เหลือ</h3>
    <div class="agent-stats">${agentRows}</div>
  `;
}

// ═══════════════════════════════════════════════════════════
//  หาตัว LINE RANGER — เหมือน Dashboard Line Ranger แต่แยกตามโฟลเดอร์ย่อยใน backup-id
//  backup-id\ranger, backup-id\ranger(2), ... เลือกดูทีละชุดจาก dropdown
//  แต่ละชุดมี combo ของตัวเอง ไม่ปนกัน
// ═══════════════════════════════════════════════════════════
let _rfScope = 'ALL';      // เครื่องที่เลือก
let _rfGroup = 'ALL';      // ชุด (ชื่อโฟลเดอร์ย่อย) ที่เลือก
let _rfCache = null;       // ผลรอบล่าสุด กดเปลี่ยนชุดแล้วไม่ต้องยิงถามใหม่
let _rfMoveChecked = false;

async function openRangerFindDashboard(useCache) {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const allAgents = agentsData || [];
  if (_rfScope !== 'ALL' && !allAgents.some(a => a.agent_id === _rfScope)) _rfScope = 'ALL';
  const agents = _rfScope === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === _rfScope);

  if (useCache && _rfCache) { dashLoaderStop(); renderRangerFind(_rfCache); return; }

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🔎 Line Ranger-Find — ${RANGER_CFG.label}</h2>
      <button class="btn btn-primary">🔄 รีเฟรช</button>
    </div>
    ${dashLoaderHtml(agents)}`;

  if (!allAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }

  // groupCombos: ชื่อชุด -> { combo -> จำนวน }   groupFiles: ชื่อชุด -> จำนวนไฟล์ทั้งหมด
  const groupCombos = {}, groupFiles = {};
  const perAgent = [];
  let onlineCount = 0;

  // 'folder' = อ่านชื่อตัวจากชื่อโฟลเดอร์ (backup-id\<ชุด>\<ชื่อตัว>\) ไม่ใช่จากชื่อไฟล์
  const rfRes = await pMap(agents, a => countRangerOnAgent(a.agent_id, 'folder'), null, dlTick());
  agents.forEach((a, ai) => {
    const name = a.name || a.hostname || a.agent_id;
    const res = rfRes[ai];
    if (!res || res.error) { perAgent.push({ name, agentId: a.agent_id, error: String((res && res.error) || 'ไม่ตอบกลับ') }); return; }
    onlineCount++;
    // นับเฉพาะไฟล์ที่อยู่ในโฟลเดอร์ย่อย — ไฟล์ที่วางไว้ชั้นนอกของ backup-id ไม่เอา (key '')
    const gt = res.group_totals || {};
    const gc = res.groups || {};
    const myGroups = {};
    for (const g in gt) if (g !== '') myGroups[g] = gt[g];
    perAgent.push({
      name, agentId: a.agent_id, total: res.total_files || 0, matched: res.matched_files || 0,
      exists: res.exists, groups: myGroups, legacy: !res.groups,
      byGroup: gc,          // เก็บ combo รายเครื่องไว้ ให้หน้ารายละเอียดแจกแจงได้ว่าเครื่องไหนมีเท่าไหร่
    });
    for (const g in gc) {
      if (g === '') continue;
      const dst = groupCombos[g] || (groupCombos[g] = {});
      for (const k in gc[g]) dst[k] = (dst[k] || 0) + gc[g][k];
    }
    for (const g in gt) if (g !== '') groupFiles[g] = (groupFiles[g] || 0) + gt[g];
  });

  _rfCache = { groupCombos, groupFiles, perAgent, machines: agents.length, onlineCount };
  renderRangerFind(_rfCache);
}

// รูปตัวละครตามชื่อ combo — "anya+kappa+radish" ได้ 3 รูปเรียงซ้อนกัน
// ชื่อไหนไม่มีรูป (เช่นชื่อเกียร์) <img> จะลบตัวเองทิ้ง ไม่ขึ้นไอคอนรูปแตก
function heroImgs(comboName) {
  const parts = String(comboName || '').split('+').map(s => s.trim()).filter(Boolean);
  if (!parts.length) return '';
  // โชว์ครบทุกตัว ไม่ตัดเป็น +N — ยิ่งหลายตัวยิ่งซ้อนกันถี่ขึ้น
  // ความกว้างรวมคงที่ ~SPAN px ไม่ว่าจะกี่รูป ชื่อบนการ์ดเลยไม่โดนทับ
  const n = parts.length;
  const SIZE = 25, SPAN = 74;
  const step = n <= 1 ? SIZE : Math.max(6, Math.min(19, Math.round((SPAN - SIZE) / (n - 1))));
  const overlap = SIZE - step;
  const imgs = parts.map((p, i) =>
    `<img class="hero-img" src="/hero-img/${encodeURIComponent(p)}" alt="" loading="lazy"
          style="${i ? 'margin-left:-' + overlap + 'px;' : ''}z-index:${n - i}"
          title="${escAttr(p)}" onerror="this.remove()">`).join('');
  return `<div class="hero-imgs" title="${escAttr(parts.join(' + '))}">${imgs}</div>`;
}

// ── กดการ์ดแล้วเปิดดูข้อมูลเต็ม ──
// kind='combo' ดูโฟลเดอร์ combo นั้น | kind='name' ดูตัวละครตัวเดียว (รวมทุก combo ที่มีชื่อนี้)
let _pesCache = null;
let _pesFolders = [];        // ชื่อโฟลเดอร์ใน found-hero (hero1/hero2/…)
let _pesFolderFiles = {};    // จำนวนไฟล์ของแต่ละโฟลเดอร์ (ไว้โชว์บนปุ่ม)
const _pesPick = new Set();  // โฟลเดอร์ที่ติ๊กไว้ว่าจะโหลด
let _pesPickTouched = false;
const DETAIL_SRC = {
  ranger: { cfg: () => RANGER_CFG, mode: 'combo', nameMode: 'name', scope: () => _rfScope,
            group: () => _rfGroup, cache: () => _rfCache, unit: 'ชุด' },
  pes:    { cfg: () => ({ subpath: 'found-hero', base: 'pes', label: 'found-hero' }),
            mode: 'file', nameMode: 'file', scope: () => 'ALL',
            group: () => 'ALL', cache: () => _pesCache, unit: 'โฟลเดอร์' },
  backup: { cfg: () => BACKUP_CFG, mode: 'file', nameMode: 'file', scope: () => _backupScope,
            group: () => 'ALL', cache: () => _backupCache, unit: 'ชุด' },
};
let _detailSrc = 'ranger';

function rfOpenDetail(kind, key, src) {
  _detailSrc = src || 'ranger';
  const S = DETAIL_SRC[_detailSrc];
  const c = S.cache();
  if (!c) return;
  const grp = S.group();
  const inScope = grp === 'ALL' ? Object.keys(c.groupCombos) : [grp];
  const isName = (kind === 'name');
  const hit = (combo) => isName
    ? combo.split('+').map(s => s.trim()).includes(key)
    : combo === key;

  // แจกแจงตามชุด + เก็บ combo ที่เกี่ยวข้อง (กรณีดูรายตัว)
  const bySet = {}, byCombo = {};
  let total = 0;
  inScope.forEach(g => {
    const src = c.groupCombos[g] || {};
    for (const k in src) if (hit(k)) {
      bySet[g] = (bySet[g] || 0) + src[k];
      byCombo[k] = (byCombo[k] || 0) + src[k];
      total += src[k];
    }
  });

  // แจกแจงรายเครื่อง (เก็บ agentId ไว้ด้วยสำหรับปุ่มโหลดเฉพาะเครื่อง)
  const byPc = {};
  const byPcAgent = {};
  (c.perAgent || []).forEach(p => {
    const gm = p.byGroup || {};
    let n = 0;
    for (const g in gm) {
      if ((_detailSrc === 'ranger' && g === '') || (grp !== 'ALL' && g !== grp)) continue;
      for (const k in gm[g]) if (hit(k)) n += gm[g][k];
    }
    if (n) {
      byPc[p.name] = n;
      if (p.agentId) byPcAgent[p.name] = p.agentId;
    }
  });

  const rows = (obj, icon) => {
    const keys = Object.keys(obj).sort((a, b) => obj[b] - obj[a] || a.localeCompare(b));
    if (!keys.length) return '<div style="color:var(--text-dim); font-size:13px">— ไม่มี —</div>';
    return '<div class="agent-stats">' + keys.map(k =>
      `<div class="agent-stat"><span>${icon} ${escHtml(k)}</span><span><b style="color:var(--accent)">${obj[k].toLocaleString()}</b> id</span></div>`
    ).join('') + '</div>';
  };

  const pcKeys = Object.keys(byPc).sort((a, b) => byPc[b] - byPc[a] || a.localeCompare(b));
  const pcRowsHtml = pcKeys.length ? ('<div class="agent-stats">' + pcKeys.map(k => {
    const aid = byPcAgent[k];
    const zipLabel = escHtml(_safeZipName(k) + '.zip');
    const btns = (_detailSrc === 'ranger' && aid)
      ? `<span style="display:inline-flex; align-items:center; gap:6px; margin-left:10px">`
        + `<button class="btn" style="padding:3px 8px; font-size:11px" onclick="rfExport('${escAttr(kind)}', '${escAttr(key)}', '${escAttr(_detailSrc)}', false, '${escAttr(aid)}')" title="โหลดเฉพาะเครื่อง ${escAttr(k)} เป็น ${zipLabel} (อิงช่องติ๊กย้ายออกมา)">📦 โหลด</button>`
        + `<button class="btn" style="padding:3px 8px; font-size:11px; border-color:var(--danger); color:var(--danger)" onclick="rfExport('${escAttr(kind)}', '${escAttr(key)}', '${escAttr(_detailSrc)}', true, '${escAttr(aid)}')" title="ย้ายไฟล์เฉพาะเครื่อง ${escAttr(k)} ออกมาเป็น ${zipLabel}">📤 ย้ายออก</button>`
        + `</span>`
      : '';
    return `<div class="agent-stat"><span>🖥️ ${escHtml(k)}</span><span style="display:flex; align-items:center; flex-wrap:wrap; justify-content:flex-end"><span><b style="color:var(--accent)">${byPc[k].toLocaleString()}</b> id</span>${btns}</span></div>`;
  }).join('') + '</div>') : '<div style="color:var(--text-dim); font-size:13px">— ไม่มี —</div>';

  const parts = key.split('+').map(s => s.trim()).filter(Boolean);
  const scopeTxt = grp === 'ALL' ? ('ทุก' + S.unit) : (S.unit + ' ' + escHtml(grp));
  document.getElementById('rfDetailBody').innerHTML = `
    <div style="display:flex; align-items:center; gap:12px; margin-bottom:6px">
      <div style="display:flex">${parts.map(p =>
        `<img class="hero-img" style="width:46px; height:46px; margin-left:${parts.length > 4 ? -18 : -10}px"
              src="/hero-img/${encodeURIComponent(p)}" title="${escAttr(p)}" onerror="this.remove()">`).join('')}</div>
      <h2 style="margin:0; font-size:17px; word-break:break-word">${escHtml(key)}</h2>
    </div>
    <div style="color:var(--text-dim); font-size:12px; margin-bottom:14px">
      ${isName ? 'ตัวละคร' : parts.length + ' ชื่อในโฟลเดอร์เดียว'} · นับจาก ${scopeTxt} · ${S.scope() === 'ALL' ? 'ทุกเครื่อง' : 'เฉพาะเครื่องที่เลือก'}
    </div>
    <div class="stat-row" style="margin-bottom:16px">
      <div class="stat-tile"><div class="stat-label">id ทั้งหมด</div><div class="stat-val" style="color:var(--success)">${total.toLocaleString()}</div></div>
      <div class="stat-tile"><div class="stat-label">อยู่ในชุด</div><div class="stat-val">${Object.keys(bySet).length}</div></div>
      <div class="stat-tile"><div class="stat-label">พบในเครื่อง</div><div class="stat-val">${Object.keys(byPc).length}</div></div>
    </div>
    <h3 style="font-size:13px; color:var(--text-secondary); margin:0 0 8px">แยกตาม${S.unit}</h3>
    ${rows(bySet, '📁')}
    ${isName ? `<h3 style="font-size:13px; color:var(--text-secondary); margin:16px 0 8px">อยู่ในโฟลเดอร์ไหนบ้าง (${Object.keys(byCombo).length} แบบ)</h3>${rows(byCombo, '🧩')}` : ''}
    <h3 style="font-size:13px; color:var(--text-secondary); margin:16px 0 8px">แยกตามเครื่อง${_detailSrc === 'ranger' ? ' <span style="color:var(--text-dim); font-weight:400">(โหลดเฉพาะเครื่องได้ไฟล์ ชื่อเครื่อง.zip)</span>' : ''}</h3>
    ${pcRowsHtml}

    <h3 style="font-size:13px; color:var(--text-secondary); margin:18px 0 8px">โหลดไฟล์ออกมาเป็น .zip</h3>
    <div style="border:1px solid var(--border); border-radius:10px; padding:12px 14px; background:var(--bg-card)">
      <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer; margin-bottom:10px">
        <input type="checkbox" id="rfExportMove" ${_rfMoveChecked && _detailSrc === 'ranger' ? 'checked' : ''} style="width:auto">
        <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
      </label>
      <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center">
        <button class="btn btn-primary" id="rfExportBtn"
                onclick="rfExport('${escAttr(kind)}', '${escAttr(key)}', '${escAttr(_detailSrc)}')">📦 โหลด .zip (${total.toLocaleString()} id จาก ${Object.keys(byPc).length} เครื่อง)</button>
        <button class="btn" id="rfExportMoveBtn" style="border-color:var(--danger); color:var(--danger)"
                onclick="rfExport('${escAttr(kind)}', '${escAttr(key)}', '${escAttr(_detailSrc)}', true)"
                title="zip แล้วลบต้นทางหลังส่งขึ้น server สำเร็จ (ถามยืนยันก่อน)">📤 ย้ายออกมา</button>
      </div>
      <div id="rfExportProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="rfExportMsg" style="color:var(--text-secondary)"></span>
          <span id="rfExportPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="rfExportBar" style="width:0%"></div></div>
      </div>
      <div style="font-size:11px; color:var(--text-dim); margin-top:8px">
        โครงในไฟล์ zip: <code>${escHtml(Object.keys(bySet)[0] || 'ranger')}/${escHtml(isName ? (Object.keys(byCombo)[0] || key) : key)}/…</code>
        · รวมจากทุกเครื่องเป็นไฟล์เดียว
      </div>
    </div>
  `;
  document.getElementById('rfDetailModal').classList.add('show');
}

// สั่ง export จากการ์ดตัวเดียว (ในหน้าต่างรายละเอียด) — รองรับโหลดเฉพาะเครื่อง (overrideAgentId)
function rfExport(kind, key, src, forceMove, overrideAgentId) {
  const realSrc = src || 'ranger';
  const S = DETAIL_SRC[realSrc];
  const cfg = S.cfg();
  const move = forceMove === true ? true : !!(document.getElementById('rfExportMove') || {}).checked;
  const scope = overrideAgentId || S.scope();
  const isSingleRanger = (realSrc === 'ranger' && scope && scope !== 'ALL');
  const pcName = isSingleRanger ? _agentNameById(scope) : '';
  const safePc = isSingleRanger ? _safeZipName(pcName) : '';
  return rfRunExport({
    // หน้า PES + Backup คัดเป็นรายไฟล์ (ชื่ออยู่ในชื่อไฟล์) ส่วน Line Ranger คัดเป็นโฟลเดอร์
    mode: (realSrc === 'pes' || realSrc === 'backup') ? 'file' : kind,
    submode: (kind === 'name') ? 'name' : 'combo',
    key: key, move: move,
    subpath: cfg.subpath, base: cfg.base, scope: scope,
    group: S.group(),
    label: isSingleRanger ? safePc : ((move ? 'move_' : '') + key),
    fileName: isSingleRanger ? (safePc + '.zip') : ((move ? 'move_' : '') + key.replace(/\+/g, '_') + '.zip'),
    confirmText: isSingleRanger
      ? `⚠️ ย้ายไฟล์ของ "${key}" ออกจากเครื่อง ${pcName} ?`
      : `⚠️ ย้ายไฟล์ของ "${key}" ออกจากทุกเครื่องที่เลือก ?`,
    ui: { btn: forceMove === true ? 'rfExportMoveBtn' : 'rfExportBtn', prog: 'rfExportProg', msg: 'rfExportMsg', bar: 'rfExportBar', pct: 'rfExportPct' },
  });
}

// สั่ง export ทุกชุดที่ติ๊กไว้ + ตามตัวกรองชื่อที่ตั้งอยู่ (ปุ่มโหลดทั้งหมด)
function rfExportAll(forceMove) {
  const sets = [..._rfSets];
  if (!sets.length) { toast('ยังไม่ได้ติ๊กชุดที่จะโหลด', 'error'); return; }
  const move = forceMove === true ? true : !!(document.getElementById('rfAllMove') || {}).checked;
  const names = [..._rfPick];
  const tag = names.length ? names.slice(0, 3).join('_') + (names.length > 3 ? '_etc' : '') : 'all';
  const isSingle = (_rfScope && _rfScope !== 'ALL');
  const pcName = isSingle ? _agentNameById(_rfScope) : '';
  const safePc = isSingle ? _safeZipName(pcName) : '';
  return rfRunExport({
    mode: 'multi', key: '', groups: sets, names: names, match: _rfMode, move: move,
    label: isSingle ? safePc : ((move ? 'move_' : '') + tag),
    fileName: isSingle ? (safePc + '.zip') : ((move ? 'move_' : '') + 'backup-id_' + tag + '.zip'),
    confirmText: isSingle
      ? `⚠️ ย้ายไฟล์จาก ${sets.length} ชุด${names.length ? ` (กรอง ${names.length} ตัว)` : ''} ออกจากเครื่อง ${pcName} ?`
      : `⚠️ ย้ายไฟล์จาก ${sets.length} ชุด ออกจากทุกเครื่องที่เลือก ?`,
    ui: { btn: forceMove === true ? 'rfAllMoveBtn' : 'rfAllBtn', prog: 'rfAllProg', msg: 'rfAllMsg', bar: 'rfAllBar', pct: 'rfAllPct' },
  });
}

// โหลด/ย้ายไฟล์เฉพาะเครื่องที่เลือกในหน้า Line Ranger-Find และตั้งชื่อ zip ตามชื่อเครื่อง
async function rfExportAgent(agentId, agentName, idx, forceMove) {
  const sets = [..._rfSets];
  if (!sets.length) { toast('ยังไม่ได้ติ๊กชุดที่จะโหลด', 'error'); return; }
  const move = forceMove === true
    ? true
    : !!((document.getElementById('rfPcMove') || document.getElementById('rfAllMove') || {}).checked);
  const names = [..._rfPick];
  const safePc = _safeZipName(agentName);
  const b1 = document.getElementById('rfPcBtn_' + idx);
  const b2 = document.getElementById('rfPcMoveBtn_' + idx);
  if (b1) b1.disabled = true;
  if (b2) b2.disabled = true;
  try {
    return await rfRunExport({
      mode: 'multi', key: '', groups: sets, names: names, match: _rfMode, move: move,
      scope: agentId,
      label: safePc,
      fileName: safePc + '.zip',
      confirmText: `⚠️ ย้ายไฟล์จาก ${sets.length} ชุด${names.length ? ` (กรอง ${names.length} ตัว)` : ''} ออกจากเครื่อง ${agentName} ?`,
      ui: {
        btn: forceMove === true ? ('rfPcMoveBtn_' + idx) : ('rfPcBtn_' + idx),
        prog: 'rfPcProg_' + idx, msg: 'rfPcMsg_' + idx, bar: 'rfPcBar_' + idx, pct: 'rfPcPct_' + idx,
      },
    });
  } finally {
    if (b1) b1.disabled = false;
    if (b2) b2.disabled = false;
  }
}

// ตัวรันจริง: ทุกเครื่อง zip โฟลเดอร์ที่ตรง → ส่งขึ้น server → รวมเป็นไฟล์เดียวแล้วโหลด
async function rfRunExport(o) {
  const move = !!o.move;
  const btn = document.getElementById(o.ui.btn);
  const msg = document.getElementById(o.ui.msg);
  const allAgents = agentsData || [];
  const scope = o.scope || _rfScope;          // หน้าอื่นส่ง scope ของตัวเองมาได้
  const agents = scope === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === scope);
  if (!agents.length) { toast('ไม่มีเครื่องออนไลน์', 'error'); return; }
  // ตัวกรองชื่อไฟล์ทำงานที่ agent — เครื่องที่ยังใช้ agent เก่าจะส่งมาทั้งโฟลเดอร์
  // โหลด (คัดลอก) ยังปลอดภัย เพราะ server กรองให้อีกชั้นตอนรวม zip
  // แต่ "ย้ายออกมา" อันตราย: agent เก่าจะลบทั้งโฟลเดอร์ ไม่ใช่แค่แบบที่เลือก → บล็อกไว้
  const hasFilter = (o.pats && o.pats.length) || (o.pats_re && o.pats_re.length);
  const oldAgents = hasFilter
    ? agents.filter(a => !((a.caps || []).includes('export_pats'))).map(a => a.name || a.hostname || a.agent_id)
    : [];
  if (move && oldAgents.length) {
    alert('⛔ ย้ายออกมาแบบเลือกเฉพาะบางแบบยังไม่ได้ — เครื่องพวกนี้ยังใช้ agent เวอร์ชันเก่า\n\n'
      + oldAgents.slice(0, 10).join(', ')
      + (oldAgents.length > 10 ? ` (และอีก ${oldAgents.length - 10} เครื่อง)` : '')
      + '\n\nagent เก่าจะลบ "ทั้งโฟลเดอร์" ไม่ใช่แค่แบบที่เลือก → รัน start_agent.bat ที่เครื่องพวกนั้นก่อน\n'
      + '(ปุ่มโหลด/คัดลอก ใช้ได้ปกติ — server กรองให้แล้ว)');
    return;
  }
  if (move && !confirm(`${o.confirmText}\n\n(${agents.length} เครื่อง) ไฟล์ต้นทางจะถูกลบหลังส่งขึ้น server สำเร็จ — กู้คืนไม่ได้`)) return;

  if (btn) btn.disabled = true;
  const prog = document.getElementById(o.ui.prog);
  const bar = document.getElementById(o.ui.bar);
  const pct = document.getElementById(o.ui.pct);
  if (prog) prog.style.display = 'block';
  const setMsg = (t, p) => {
    if (msg) msg.textContent = t;
    if (p != null && bar) { bar.style.width = Math.round(p) + '%'; }
    if (p != null && pct) { pct.textContent = Math.round(p) + '%'; }
  };
  setMsg(`กำลังสั่ง ${agents.length} เครื่องบีบไฟล์...`, 0);

  const job = await new Promise((resolve) => {
    let done = false;
    socket.once('export_started', (d) => { done = true; resolve(d); });
    socket.emit('request_export', {
      agent_ids: agents.map(a => a.agent_id),
      subpath: o.subpath || RANGER_CFG.subpath, base_match: o.base || RANGER_CFG.base,
      group: o.group || 'ALL', mode: o.mode, key: o.key || '',
      groups: o.groups || null, names: o.names || [], match: o.match || 'only',
      submode: o.submode || 'combo',
      pats: o.pats || null, pats_re: o.pats_re || null, pats_not: !!o.pats_not,
      move: move, label: o.label,
    });
    setTimeout(() => { if (!done) resolve(null); }, 20000);
  });
  if (!job || !job.job) { setMsg('เริ่มงานไม่สำเร็จ'); if (btn) btn.disabled = false; return; }

  // รอจนทุกเครื่อง "ตอบกลับ" (ไม่ใช่รอแต่ไฟล์ — เครื่องที่ไม่มีโฟลเดอร์ตรงจะไม่ส่ง zip มาเลย)
  const t0 = Date.now();
  let st = null;
  while (Date.now() - t0 < 20 * 60 * 1000) {
    await _sleep(1200);
    try { st = await (await fetch('/export-status/' + job.job)).json(); } catch (e) { continue; }
    setMsg(`ตอบ ${st.replied}/${st.expect} · ได้ ZIP ${st.done} · ไม่มีไฟล์ ${st.no_files || 0} · ผิดพลาด ${st.failed == null ? (st.errors || []).length : st.failed} · รอ ${st.pending == null ? Math.max(0, st.expect - st.replied) : st.pending} · ${st.files.toLocaleString()} ไฟล์`,
           st.expect ? (st.replied / st.expect) * 90 : 0);
    if (st.finished) break;
  }

  if (st && !st.finished) {
    const pending = st.pending == null ? Math.max(0, st.expect - st.replied) : st.pending;
    const pendingNames = (st.pending_agents || []).join(', ');
    setMsg(`ยังโหลดไม่ครบ: ตอบ ${st.replied}/${st.expect} · ค้าง ${pending}${pendingNames ? ` (${pendingNames})` : ''} · ตรวจเครื่องแล้วลองใหม่`, 90);
    toast(`ยังได้คำตอบไม่ครบ ${st.expect} เครื่อง จึงไม่สร้าง ZIP ที่ข้อมูลขาด`, 'error');
    if (btn) btn.disabled = false;
    return;
  }

  if (st && st.failed) {
    const failedNames = (st.failed_agents || []).join(', ');
    const errSample = (st.errors || [])[0] || 'ตรวจ log ที่ server';
    // ถ้ายังมีไฟล์จากเครื่องที่สำเร็จอยู่แล้ว ให้ user เลือกได้ว่าจะโหลดเท่าที่ได้ หรือยกเลิก
    // (เดิมบล็อกทันที เครื่องเดียวที่พังทำให้เครื่องอื่นเสียเปล่าทั้งหมด)
    if (st.files) {
      const okToDL = confirm(
        'ตอบครบ ' + st.replied + '/' + st.expect + ' แต่ ' + st.failed + ' เครื่องผิดพลาด' +
        (failedNames ? ' (' + failedNames + ')' : '') +
        ':\n' + errSample +
        '\n\nจะโหลด ZIP จากเครื่องที่สำเร็จ ' + st.done + '/' + st.expect + ' เครื่อง · ' +
        st.files.toLocaleString() + ' ไฟล์ ไหม ?\n' +
        '(เครื่องที่พัง เช่น เนื้อที่เต็ม ต้องไปเคลียร์เองแล้วค่อยสั่งใหม่)'
      );
      if (!okToDL) {
        setMsg('ตอบครบ ' + st.replied + '/' + st.expect + ' แต่ ' + st.failed + ' เครื่องผิดพลาด' +
               (failedNames ? ' (' + failedNames + ')' : '') + ': ' + errSample, 90);
        if (btn) btn.disabled = false;
        return;
      }
      // ลุยต่อ: ตกผ่านไปโค้ดดาวน์โหลดด้านล่าง (ไม่ return)
    } else {
      setMsg('ตอบครบ ' + st.replied + '/' + st.expect + ' แต่ ' + st.failed + ' เครื่องผิดพลาด' +
             (failedNames ? ' (' + failedNames + ')' : '') + ': ' + errSample, 90);
      toast('ไม่มีไฟล์จากเครื่องไหนสำเร็จเลย จึงไม่สร้าง ZIP', 'error');
      if (btn) btn.disabled = false;
      return;
    }
  }

  if (!st || !st.files) {
    setMsg(st && st.errors && st.errors.length ? ('ไม่ได้ไฟล์: ' + st.errors[0]) : 'ไม่พบไฟล์ที่ตรงในเครื่องไหนเลย', 100);
    toast('ไม่มีไฟล์ให้โหลด', 'error');
    if (btn) btn.disabled = false;
    return;
  }

  // ดึงไฟล์ที่รวมแล้วมาเป็น blob (จะได้รู้ว่าเสร็จจริงตอนไหน แทนการเด้ง URL แล้วเงียบ)
  setMsg(`กำลังรวม ${st.files.toLocaleString()} ไฟล์ที่ server...`, 93);
  try {
    const resp = await fetch('/export-download/' + job.job);
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    setMsg('กำลังดาวน์โหลด...', 97);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = o.fileName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    // จำนวนไฟล์จริงรู้ตอน server รวม zip เสร็จ (กรองแล้ว) → ถามสถานะอีกครั้งให้เลขตรง
    let got = st.files, oldList = st.unfiltered || [];
    try {
      const st2 = await (await fetch('/export-status/' + job.job)).json();
      if (st2 && typeof st2.kept === 'number') got = st2.kept;
      if (st2 && st2.unfiltered) oldList = st2.unfiltered;
    } catch (e) {}
    const noFileNames = (st.no_file_agents || []).join(', ');
    const machineSummary = `ZIP ${st.done}/${st.expect} เครื่อง${st.no_files ? ` · ไม่มีไฟล์ ${st.no_files}${noFileNames ? ` (${noFileNames})` : ''}` : ''}`;
    setMsg(`เสร็จแล้ว · ${machineSummary} · ${got.toLocaleString()} ไฟล์ · ${(blob.size / 1048576).toFixed(1)} MB`, 100);
    toast(move ? `ย้ายออกมาแล้ว ${got} ไฟล์ จาก ${st.done}/${st.expect} เครื่อง` : `โหลดแล้ว ${got} ไฟล์ จาก ${st.done}/${st.expect} เครื่อง`, 'success');
    if (hasFilter && oldList.length) {
      toast(`⚠️ ${oldList.length} เครื่องยังใช้ agent เก่า — server กรองให้แล้ว แต่ควรรัน start_agent.bat`, 'info');
    }
  } catch (e) {
    setMsg('ดาวน์โหลดล้มเหลว: ' + (e.message || e), 100);
    toast('ดาวน์โหลดล้มเหลว', 'error');
  }
  if (btn) btn.disabled = false;
}

// ── ชุดที่ติ๊กไว้สำหรับปุ่มโหลดทั้งหมด (ว่าง = ยังไม่เคยตั้ง → ติ๊กทุกชุดให้เอง) ──
let _rfSets = new Set();
let _rfSetsInit = false;
function rfToggleSet(g, ev) {
  if (ev) { ev.preventDefault(); ev.stopPropagation(); }   // อย่าให้ไปสลับ "ดูเฉพาะชุดนี้"
  if (_rfSets.has(g)) _rfSets.delete(g); else _rfSets.add(g);
  openRangerFindDashboard(true);
}
function rfSetsAll(on) {
  const names = (_rfCache && _rfCache.groupFiles) ? Object.keys(_rfCache.groupFiles) : [];
  _rfSets = on ? new Set(names) : new Set();
  openRangerFindDashboard(true);
}

function rfGroupLabel(g) { return '📁 ' + g; }
function rfPickGroup(g) { _rfGroup = g; openRangerFindDashboard(true); }
function rfShowAll() { _rfGroup = 'ALL'; openRangerFindDashboard(true); }

// ── ตัวกรองชื่อตัว: ติ๊กเลือกจากชื่อที่ "เจอจริง" ในข้อมูล (เซ็ตว่าง = แสดงทั้งหมด) ──
let _rfPick = new Set();
let _rfFav = new Set();   // ตัวโปรด (ติดดาว) — ขึ้นก่อนเสมอ
let _rfPickQ = '';        // คำค้นในรายการติ๊ก
// เงื่อนไขจับคู่ combo กับชื่อที่ติ๊ก
//   only = combo ประกอบจากชื่อที่เลือกเท่านั้น ไม่ปนตัวอื่น  (ค่าเริ่มต้น)
//   all  = ต้องมีชื่อที่เลือกครบทุกตัว (ปนตัวอื่นได้)
//   any  = มีตัวใดตัวหนึ่งที่เลือกก็พอ
let _rfMode = 'only';
try {
  const saved = JSON.parse(localStorage.getItem('rfPick') || '[]');
  if (Array.isArray(saved)) _rfPick = new Set(saved);
  const fav = JSON.parse(localStorage.getItem('rfFav') || '[]');
  if (Array.isArray(fav)) _rfFav = new Set(fav);
  const mode = localStorage.getItem('rfMode');
  if (mode) _rfMode = mode;
  else {
    const old = localStorage.getItem('rfMatchAll');   // ค่าเก่าจากเวอร์ชันก่อน
    if (old !== null) _rfMode = (old === '1') ? 'all' : 'any';
  }
} catch (e) {}

function rfSavePick() {
  try { localStorage.setItem('rfPick', JSON.stringify([..._rfPick])); } catch (e) {}
}
function rfSaveFav() {
  try { localStorage.setItem('rfFav', JSON.stringify([..._rfFav])); } catch (e) {}
}
function rfIsFav(n) { return _rfFav.has(n); }
function rfToggleFav(n, ev) {
  if (ev) { ev.preventDefault(); ev.stopPropagation(); }   // กดดาวต้องไม่ไปติ๊ก checkbox
  if (_rfFav.has(n)) _rfFav.delete(n); else _rfFav.add(n);
  rfSaveFav(); openRangerFindDashboard(true);
}
function rfPickFavs() {                                    // เลือกเฉพาะตัวโปรดรวดเดียว
  _rfPick = new Set(_rfFav);
  rfSavePick(); _rfComboPage = 0; openRangerFindDashboard(true);
}
// ── การเรียงลำดับการ์ด ──
const RF_SORTS = {
  count_desc: { label: 'จำนวน: มาก → น้อย', fn: (a, b) => b.count - a.count || a.name.localeCompare(b.name) },
  count_asc:  { label: 'จำนวน: น้อย → มาก', fn: (a, b) => a.count - b.count || a.name.localeCompare(b.name) },
  name_asc:   { label: 'ชื่อ: ก → ฮ (A → Z)', fn: (a, b) => a.name.localeCompare(b.name) },
  name_desc:  { label: 'ชื่อ: ฮ → ก (Z → A)', fn: (a, b) => b.name.localeCompare(a.name) },
  parts_asc:  { label: 'จำนวนชื่อใน combo: น้อย → มาก', fn: (a, b) => a.parts - b.parts || b.count - a.count || a.name.localeCompare(b.name) },
  parts_desc: { label: 'จำนวนชื่อใน combo: มาก → น้อย', fn: (a, b) => b.parts - a.parts || b.count - a.count || a.name.localeCompare(b.name) },
};
let _rfSort = 'count_desc';
try { const s = localStorage.getItem('rfSort'); if (s && RF_SORTS[s]) _rfSort = s; } catch (e) {}

function rfSetSort(s) {
  if (!RF_SORTS[s]) return;
  _rfSort = s;
  try { localStorage.setItem('rfSort', s); } catch (e) {}
  _rfComboPage = 0; openRangerFindDashboard(true);
}
function rfSortSelectHtml() {
  return `<select class="btn project-select" style="padding:5px 10px; font-size:12px"
                  onchange="rfSetSort(this.value)" title="เรียงลำดับการ์ด">` +
    Object.keys(RF_SORTS).map(k =>
      `<option value="${k}"${_rfSort === k ? ' selected' : ''}>↕ ${escHtml(RF_SORTS[k].label)}</option>`).join('') +
    `</select>`;
}

function rfSetMode(m) {
  _rfMode = m;
  try { localStorage.setItem('rfMode', m); } catch (e) {}
  _rfComboPage = 0; openRangerFindDashboard(true);
}
function rfTogglePick(n) {
  if (_rfPick.has(n)) _rfPick.delete(n); else _rfPick.add(n);
  rfSavePick(); openRangerFindDashboard(true);
}
// เลือกทั้งหมด = อ่านชื่อจากชิปในรายการ (เลี่ยงยัด JSON ลง attribute แล้วโดน quote ชนกัน)
function rfPickAllNames() {
  const chips = document.querySelectorAll('#rfPickList .pick-chip');
  _rfPick = new Set([...chips].map(c => c.dataset.name));
  rfSavePick(); openRangerFindDashboard(true);
}
function rfClearPick() { _rfPick.clear(); rfSavePick(); openRangerFindDashboard(true); }
function rfSetPickQ(v) {
  _rfPickQ = (v || '').trim().toLowerCase();
  const list = document.getElementById('rfPickList');
  if (!list) return;
  list.querySelectorAll('.pick-chip').forEach(c => {
    c.style.display = (!_rfPickQ || (c.dataset.name || '').toLowerCase().includes(_rfPickQ)) ? '' : 'none';
  });
}
// combo ผ่านตัวกรองไหม — ไม่ได้เลือกอะไรเลย = ผ่านหมด
//   only : ทุกชื่อใน combo ต้องอยู่ในกลุ่มที่เลือก (ได้ combo ที่ประกอบจากกลุ่มนี้ล้วนๆ)
//   all  : ต้องมีชื่อที่เลือกครบทุกตัว (ปนตัวอื่นได้)
//   any  : มีตัวใดตัวหนึ่งก็พอ
function rfComboPass(comboName) {
  if (!_rfPick.size) return true;
  const parts = comboName.split('+').map(s => s.trim()).filter(Boolean);
  if (_rfMode === 'all') return [..._rfPick].every(n => parts.includes(n));
  if (_rfMode === 'any') return parts.some(p => _rfPick.has(p));
  return parts.every(p => _rfPick.has(p));      // only
}

// ── แบ่งหน้าการ์ด combo (ข้อมูลเยอะ เลื่อนยาวไม่ไหว) ──
const RF_PER_PAGE = 40;
let _rfComboPage = 0;
let _rfQ = '';                 // คำค้นจากช่องค้นหาบนแถบเครื่องมือ

function rfGoComboPage(p) { _rfComboPage = Math.max(0, p); openRangerFindDashboard(true); }
function rfSetQuery(v) {
  _rfQ = (v || '').trim().toLowerCase();
  _rfComboPage = 0;
  openRangerFindDashboard(true);
}

// แถบเลขหน้า: ‹ 1 2 3 › + บอกช่วงที่กำลังดู
function gridPagerHtml(page, totalPages, total, perPage, fnName) {
  if (totalPages <= 1) return '';
  let nums = '';
  const win = 9;                                    // โชว์ปุ่มเลขทีละ 9 หน้า กันปุ่มล้นตอนหน้าเยอะ
  let from = Math.max(0, Math.min(page - Math.floor(win / 2), totalPages - win));
  let to = Math.min(totalPages, from + win);
  if (from > 0) nums += `<button class="btn" onclick="${fnName}(0)">1</button><span style="color:var(--text-dim)">…</span>`;
  for (let i = from; i < to; i++) {
    nums += `<button class="btn${i === page ? ' active' : ''}" onclick="${fnName}(${i})">${i + 1}</button>`;
  }
  if (to < totalPages) nums += `<span style="color:var(--text-dim)">…</span><button class="btn" onclick="${fnName}(${totalPages - 1})">${totalPages}</button>`;
  const a = page * perPage + 1, b = Math.min((page + 1) * perPage, total);
  return `<div class="grid-pager">
    <button class="btn" onclick="${fnName}(${page - 1})" ${page === 0 ? 'disabled' : ''}>‹ ก่อนหน้า</button>
    ${nums}
    <button class="btn" onclick="${fnName}(${page + 1})" ${page >= totalPages - 1 ? 'disabled' : ''}>ถัดไป ›</button>
    <span class="gp-info">${a}-${b} / ${total}</span>
  </div>`;
}

function renderRangerFind(data) {
  const { groupCombos, groupFiles, perAgent, machines, onlineCount } = data;
  const content = document.getElementById('contentArea');

  // รายชื่อชุดทั้งหมด เรียง ranger, ranger(2), ranger(3) ตามเลขในวงเล็บ
  const groupNames = Object.keys(groupFiles).length ? Object.keys(groupFiles) : Object.keys(groupCombos);
  groupNames.sort((a, b) => _numIn(a) - _numIn(b) || a.localeCompare(b));
  if (_rfGroup !== 'ALL' && !groupNames.includes(_rfGroup)) _rfGroup = 'ALL';

  // รายชื่อตัวทั้งหมดที่เจอ (ทุกชุดรวมกัน) — ใช้เป็นตัวเลือกในกล่องติ๊ก ไม่ผูกกับชุด/ตัวกรอง
  const allNameCount = {};
  groupNames.forEach(g => {
    const src = groupCombos[g] || {};
    for (const k in src) k.split('+').map(s => s.trim()).filter(Boolean).forEach(n => {
      allNameCount[n] = (allNameCount[n] || 0) + src[k];
    });
  });
  const allNames = Object.keys(allNameCount).sort((a, b) => allNameCount[b] - allNameCount[a] || a.localeCompare(b));
  // ชื่อที่เคยติ๊กไว้แต่รอบนี้ไม่มีในข้อมูลแล้ว ตัดทิ้ง กันกรองจนว่างเปล่าแบบงงๆ
  if (_rfPick.size) {
    const before = _rfPick.size;
    _rfPick = new Set([..._rfPick].filter(n => n in allNameCount));
    if (_rfPick.size !== before) rfSavePick();
  }

  // รวม combo ของชุดที่เลือก (ALL = รวมทุกชุด) แล้วกรองตามชื่อที่ติ๊ก
  const combosMap = {};
  const picked = _rfGroup === 'ALL' ? groupNames : [_rfGroup];
  picked.forEach(g => {
    const src = groupCombos[g] || {};
    for (const k in src) if (rfComboPass(k)) combosMap[k] = (combosMap[k] || 0) + src[k];
  });
  const combos = Object.keys(combosMap)
    .filter(k => !_rfQ || k.toLowerCase().includes(_rfQ))     // ช่องค้นหาบนแถบเครื่องมือ
    .map(k => ({ name: k, count: combosMap[k], parts: k.split('+').filter(Boolean).length }))
    .sort(RF_SORTS[_rfSort].fn);

  // รวมรายชื่อภายในชุดที่เลือก
  const nameTotals = {}, nameCombos = {};
  combos.forEach(c => c.name.split('+').map(s => s.trim()).filter(Boolean).forEach(n => {
    nameTotals[n] = (nameTotals[n] || 0) + c.count;
    nameCombos[n] = (nameCombos[n] || 0) + 1;
  }));
  const names = Object.keys(nameTotals)
    .filter(n => !_rfPick.size || _rfPick.has(n))     // ติ๊กแล้วโชว์เฉพาะที่ติ๊ก
    .map(n => ({
      name: n, count: nameTotals[n], combos: nameCombos[n], fav: rfIsFav(n), parts: 1,
      main: RANGER_MAIN_NAMES.some(m => m.toLowerCase() === n.toLowerCase()),
    // ตัวโปรดขึ้นก่อนเสมอ ที่เหลือเรียงตามที่เลือกไว้
    })).sort((a, b) => (b.fav - a.fav) || RF_SORTS[_rfSort].fn(a, b));

  const filesInScope = picked.reduce((s, g) => s + (groupFiles[g] || 0), 0);
  const idsInScope = combos.reduce((s, c) => s + c.count, 0);

  const groupOpts = `<option value="ALL"${_rfGroup === 'ALL' ? ' selected' : ''}>🗂️ รวมทุกชุด (${groupNames.length})</option>` +
    groupNames.map(g => `<option value="${escAttr(g)}"${_rfGroup === g ? ' selected' : ''}>${escHtml(rfGroupLabel(g))} — ${(groupFiles[g] || 0).toLocaleString()} ไฟล์</option>`).join('');

  // ครั้งแรกที่มีข้อมูล → ติ๊กทุกชุดไว้ก่อน (ปุ่มโหลดทั้งหมดจะได้พร้อมใช้ทันที)
  if (!_rfSetsInit && groupNames.length) { _rfSets = new Set(groupNames); _rfSetsInit = true; }
  _rfSets = new Set([..._rfSets].filter(g => groupNames.includes(g)));   // ตัดชุดที่หายไปแล้วออก

  // การ์ดสรุปรายชุด กดเลือกชุดได้เลย ไม่ต้องไปกด dropdown
  const groupCards = groupNames.map(g => {
    // การ์ดชุดนับตามตัวกรองด้วย จะได้ตรงกับตัวเลขข้างล่าง
    const src = groupCombos[g] || {};
    const keys = Object.keys(src).filter(rfComboPass);
    const cnt = keys.reduce((s, k) => s + src[k], 0);
    const kinds = keys.length;
    const on = (_rfGroup === g);
    return `<div class="hero-card rf-group${on ? ' main-name' : ''}" style="cursor:pointer"
                 onclick="rfPickGroup('${escAttr(g)}')"
                 title="กดเพื่อดูเฉพาะชุดนี้">
      <label class="set-tick" onclick="rfToggleSet('${escAttr(g)}', event)" title="ติ๊กเพื่อรวมชุดนี้ตอนกดโหลดทั้งหมด">
        <input type="checkbox" ${_rfSets.has(g) ? 'checked' : ''} onclick="rfToggleSet('${escAttr(g)}', event)">
      </label>
      <div class="hero-name" style="padding-left:20px">${escHtml(g)}</div>
      <div class="hero-count">${cnt.toLocaleString()}</div>
      <div class="hero-sub">${kinds} combo · ${(groupFiles[g] || 0).toLocaleString()} ไฟล์</div>
    </div>`;
  }).join('');

  const nameCards = names.length ? names.map(n => `
    <div class="hero-card rg-card clickable with-img${n.main ? ' main-name' : ''}" data-name="${escAttr(n.name)}"
         onclick="rfOpenDetail('name', '${escAttr(n.name)}')" title="กดดูข้อมูลเต็มของ ${escAttr(n.name)}">
      ${n.fav ? '<span class="fav-star" title="ตัวโปรด">★</span>' : ''}
      ${heroImgs(n.name)}
      <div class="hero-name" title="${escHtml(n.name)}">${escHtml(n.name)}</div>
      <div class="hero-count">${n.count.toLocaleString()}</div>
      <div class="hero-sub">${n.combos} แบบ</div>
    </div>`).join('') : '<div class="empty-state" style="grid-column:1/-1"><div class="icon">📭</div><h3>ชุดนี้ยังไม่มีชื่อฮีโร่</h3></div>';

  // แบ่งหน้า: ตัดเฉพาะการ์ดของหน้าปัจจุบันมาวาด
  const comboPages = Math.max(1, Math.ceil(combos.length / RF_PER_PAGE));
  if (_rfComboPage >= comboPages) _rfComboPage = comboPages - 1;
  const comboSlice = combos.slice(_rfComboPage * RF_PER_PAGE, (_rfComboPage + 1) * RF_PER_PAGE);
  const comboPager = gridPagerHtml(_rfComboPage, comboPages, combos.length, RF_PER_PAGE, 'rfGoComboPage');

  const comboCards = comboSlice.length ? comboSlice.map(c => {
    const parts = c.name.split('+').filter(Boolean);
    return `<div class="hero-card rg-card clickable with-img${parts.length > 1 ? ' combo' : ''}" data-name="${escAttr(c.name)}"
      onclick="rfOpenDetail('combo', '${escAttr(c.name)}')" title="กดดูข้อมูลเต็มของ ${escAttr(c.name)}">
      ${heroImgs(c.name)}
      <div class="hero-name" title="${escHtml(c.name)}">${escHtml(c.name)}</div>
      <div class="hero-count">${c.count.toLocaleString()}</div>
      <div class="hero-sub">${parts.length > 1 ? parts.length + ' ชื่อ/ไฟล์' : 'ชื่อเดียว'}</div>
    </div>`;
  }).join('') : `<div class="empty-state" style="grid-column:1/-1"><div class="icon">📭</div><h3>${_rfQ ? 'ไม่พบ combo ที่ตรงกับคำค้น' : 'ไม่พบไฟล์ที่มีชื่อฮีโร่'}</h3></div>`;

  // กล่องติ๊กเลือกชื่อตัว — รายการมาจากชื่อที่เจอจริงในข้อมูล เรียงตามจำนวนมาก→น้อย
  // ตัวโปรดขึ้นก่อน แล้วค่อยเรียงตามจำนวน
  const sortedPick = allNames.slice().sort((a, b) =>
    (rfIsFav(b) - rfIsFav(a)) || (allNameCount[b] - allNameCount[a]) || a.localeCompare(b));
  const pickChips = sortedPick.map(n => `
    <label class="pick-chip${_rfPick.has(n) ? ' on' : ''}${rfIsFav(n) ? ' fav' : ''}" data-name="${escAttr(n)}" title="${escHtml(n)} — ${allNameCount[n]} id">
      <input type="checkbox" ${_rfPick.has(n) ? 'checked' : ''} onchange="rfTogglePick('${escAttr(n)}')">
      <span class="star" onclick="rfToggleFav('${escAttr(n)}', event)" title="ติดดาวเป็นตัวโปรด">${rfIsFav(n) ? '★' : '☆'}</span>
      ${escHtml(n)} <span class="n">${allNameCount[n]}</span>
    </label>`).join('');
  const pickPanel = allNames.length ? `
    <div class="pick-panel">
      <div class="pick-head">
        <span class="pick-title">🎯 เลือกตัวที่จะแสดง ${_rfPick.size ? '<span style="color:var(--success)">(เลือกอยู่ ' + _rfPick.size + '/' + allNames.length + ')</span>' : '<span style="color:var(--text-dim)">(ไม่ได้เลือก = แสดงทั้งหมด ' + allNames.length + ' ตัว)</span>'}</span>
        <input type="text" class="dash-search" style="min-width:150px; padding:6px 12px" placeholder="🔍 ค้นหาชื่อในรายการ" value="${escAttr(_rfPickQ)}" oninput="rfSetPickQ(this.value)">
        <button class="btn${_rfFav.size ? '' : ' '}" onclick="rfPickFavs()" ${_rfFav.size ? '' : 'disabled'} title="เลือกเฉพาะตัวที่ติดดาวไว้">★ ตัวโปรด (${_rfFav.size})</button>
        <button class="btn" onclick="rfPickAllNames()">เลือกทั้งหมด</button>
        <button class="btn" onclick="rfClearPick()">ล้างตัวกรอง</button>
      </div>
      <div class="pick-head" style="margin-bottom:8px">
        <span style="font-size:12px; color:var(--text-dim)">เงื่อนไข:</span>
        <div class="seg">
          <button class="btn${_rfMode === 'only' ? ' on' : ''}" onclick="rfSetMode('only')"
                  title="ได้ combo ที่ประกอบจากชื่อในกลุ่มที่เลือกล้วนๆ ไม่มีตัวอื่นปน">เฉพาะกลุ่มที่เลือก</button>
          <button class="btn${_rfMode === 'all' ? ' on' : ''}" onclick="rfSetMode('all')"
                  title="ต้องมีชื่อที่เลือกครบทุกตัว (มีตัวอื่นปนได้)">มีครบทุกตัว</button>
          <button class="btn${_rfMode === 'any' ? ' on' : ''}" onclick="rfSetMode('any')"
                  title="มีตัวใดตัวหนึ่งที่เลือกก็พอ">มีตัวใดก็ได้</button>
        </div>
        ${_rfPick.size ? `<span style="font-size:12px; color:var(--success)">${
          _rfMode === 'only' ? 'combo ที่ประกอบจาก <b>' + [..._rfPick].map(escHtml).join(' / ') + '</b> เท่านั้น'
          : _rfMode === 'all' ? 'ต้องมี <b>' + [..._rfPick].map(escHtml).join(' + ') + '</b> ครบทุกตัว'
          : 'มีตัวใดตัวหนึ่งใน ' + _rfPick.size + ' ตัวที่เลือก'}</span>` : ''}
      </div>
      <div class="pick-list" id="rfPickList">${pickChips}</div>
    </div>` : '';

  const legacy = perAgent.some(p => p.legacy);
  const agentRows = perAgent.map((p, idx) => {
    let right;
    const gs = Object.keys(p.groups || {});
    if (p.error) right = '<span style="color:var(--danger)">' + escHtml(p.error) + '</span>';
    else if (p.exists === false) right = '<span style="color:var(--warning)">ไม่พบโฟลเดอร์ ' + RANGER_CFG.label + '</span>';
    else {
      const detail = gs.length
        ? escHtml(gs.sort((a, b) => _numIn(a) - _numIn(b)).map(g => g + ' ' + p.groups[g]).join(' · '))
        : '<span style="color:var(--text-dim)">ไม่มีโฟลเดอร์ย่อย</span>';
      right = '<span title="ไฟล์ที่มีชื่อฮีโร่"><b style="color:var(--success)">' + p.matched.toLocaleString() + '</b> id</span>'
            + '<span style="color:var(--text-dim); margin:0 10px">·</span>'
            + '<span style="color:var(--text-secondary)">🗂️ ' + detail + '</span>';
    }
    const canExport = !p.error && p.exists !== false && p.agentId && (gs.length > 0 || p.matched > 0 || p.total > 0);
    const zipLabel = escHtml(_safeZipName(p.name) + '.zip');
    const btns = canExport
      ? '<span style="display:inline-flex; align-items:center; gap:6px; margin-right:12px">'
        + '<button class="btn" id="rfPcBtn_' + idx + '" style="padding:4px 10px; font-size:12px" '
        + 'onclick="rfExportAgent(\'' + escAttr(p.agentId) + '\', \'' + escAttr(p.name) + '\', ' + idx + ', false)" '
        + (_rfSets.size ? '' : 'disabled ')
        + 'title="โหลดเฉพาะเครื่อง ' + escAttr(p.name) + ' เป็น ' + zipLabel + ' (ถ้าติ๊ก ย้ายออกมา จะลบต้นทางด้วย)">📦 โหลด</button>'
        + '<button class="btn" id="rfPcMoveBtn_' + idx + '" style="padding:4px 10px; font-size:12px; border-color:var(--danger); color:var(--danger)" '
        + 'onclick="rfExportAgent(\'' + escAttr(p.agentId) + '\', \'' + escAttr(p.name) + '\', ' + idx + ', true)" '
        + (_rfSets.size ? '' : 'disabled ')
        + 'title="ย้ายไฟล์เฉพาะเครื่อง ' + escAttr(p.name) + ' ออกมาเป็น ' + zipLabel + ' (ลบต้นทางหลังโหลดสำเร็จ)">📤 ย้ายออก</button>'
        + '</span>'
      : '';
    const prog = canExport
      ? '<div id="rfPcProg_' + idx + '" style="display:none; width:100%">'
        + '<div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:4px">'
        + '<span id="rfPcMsg_' + idx + '" style="color:var(--text-secondary)"></span>'
        + '<span id="rfPcPct_' + idx + '" style="color:var(--accent); font-weight:700"></span>'
        + '</div><div class="progress-bar"><div class="progress-fill" id="rfPcBar_' + idx + '" style="width:0%"></div></div></div>'
      : '';
    return '<div class="agent-stat" style="flex-direction:column; align-items:stretch; gap:8px">'
      + '<div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap">'
      + '<span>🖥️ ' + escHtml(p.name) + '</span>'
      + '<span style="display:flex; align-items:center; flex-wrap:wrap; justify-content:flex-end">' + btns + '<span>' + right + '</span></span>'
      + '</div>' + prog + '</div>';
  }).join('');

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🔎 Line Ranger-Find</h2>
      <select class="btn project-select" onchange="_rfGroup=this.value; openRangerFindDashboard(true)" title="เลือกชุด (โฟลเดอร์ย่อยใน backup-id)">${groupOpts}</select>
      ${pcSelectHtml(_rfScope, '_rfScope=this.value; openRangerFindDashboard()')}
      <input type="text" class="dash-search" id="rfSearch" placeholder="🔍 ค้นหาชื่อ / combo..." value="${escAttr(_rfQ)}"
             oninput="rfSetQuery(this.value)">
      <button class="btn btn-primary" onclick="openRangerFindDashboard()">🔄 รีเฟรช</button>
    </div>
    ${legacy ? '<div style="margin-bottom:12px; padding:10px 14px; border-radius:8px; border:1px solid rgba(245,158,11,.4); background:rgba(245,158,11,.08); color:var(--warning); font-size:13px">⚠️ บางเครื่องยังเป็น agent เวอร์ชันเก่า ยังไม่ส่งข้อมูลแยกชุดมา — ของเครื่องนั้นจะถูกรวมไว้ใน "ชั้นนอก" ให้กด self-update agent ก่อน</div>' : ''}
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องทั้งหมด</div><div class="stat-val">${machines}</div></div>
      <div class="stat-tile"><div class="stat-label">ออนไลน์ (ตอบกลับ)</div><div class="stat-val" style="color:var(--success)">${onlineCount}</div></div>
      <div class="stat-tile"><div class="stat-label">จำนวนชุด</div><div class="stat-val">${groupNames.length}</div></div>
      <div class="stat-tile"><div class="stat-label">ไฟล์ในชุดที่เลือก</div><div class="stat-val" style="color:var(--accent)">${filesInScope.toLocaleString()}</div></div>
      <div class="stat-tile"><div class="stat-label">id ที่มีชื่อฮีโร่</div><div class="stat-val" style="color:var(--success)">${idsInScope.toLocaleString()}</div></div>
      <div class="stat-tile"><div class="stat-label">combo ในชุดนี้</div><div class="stat-val">${combos.length}</div></div>
    </div>
    <h3 style="margin:4px 0 12px; font-size:14px; color:var(--text-secondary)">ชุดทั้งหมดใน ${RANGER_CFG.label} — กดการ์ดเพื่อดูเฉพาะชุดนั้น ${_rfGroup === 'ALL' ? '' : '<button class="btn" style="padding:4px 10px; font-size:11px; margin-left:8px" onclick="rfShowAll()">↩ กลับไปดูรวมทุกชุด</button>'}</h3>
    <div class="hero-grid">${groupCards || '<div style="color:var(--text-dim); font-size:13px">ยังไม่มีโฟลเดอร์ย่อย</div>'}</div>
    ${groupNames.length ? `
    <div class="pick-panel" style="margin-top:12px">
      <div class="pick-head">
        <span class="pick-title">📦 โหลดทั้งหมดเป็น .zip ไฟล์เดียว
          <span style="color:var(--text-dim); font-weight:400">— ติ๊กชุดที่จะเอา (เลือกอยู่ ${_rfSets.size}/${groupNames.length} ชุด${_rfPick.size ? ` · กรองชื่อ ${_rfPick.size} ตัว` : ' · ทุกชื่อ'})</span></span>
        <button class="btn" onclick="rfSetsAll(true)">ติ๊กทุกชุด</button>
        <button class="btn" onclick="rfSetsAll(false)">เอาออกทั้งหมด</button>
      </div>
      <div class="pick-head" style="margin-bottom:0">
        <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer">
          <input type="checkbox" id="rfAllMove" ${_rfMoveChecked ? 'checked' : ''} onchange="_rfMoveChecked=this.checked; _syncMoveCheck(this.checked, ['rfPcMove'])" style="width:auto">
          <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
        </label>
        <button class="btn btn-primary" id="rfAllBtn" onclick="rfExportAll()" ${_rfSets.size ? '' : 'disabled'}>
          📦 โหลดทั้งหมด (${[..._rfSets].reduce((s, g) => s + (groupFiles[g] || 0), 0).toLocaleString()} ไฟล์)</button>
        <button class="btn" id="rfAllMoveBtn" style="border-color:var(--danger); color:var(--danger)" onclick="rfExportAll(true)" ${_rfSets.size ? '' : 'disabled'}
          title="zip ทั้งหมดแล้วลบต้นทางทุกเครื่องที่เลือกหลังส่งขึ้น server สำเร็จ (ถามยืนยันก่อน)">📤 ย้ายออกมาทั้งหมด</button>
      </div>
      <div id="rfAllProg" style="display:none; margin-top:10px">
        <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:5px">
          <span id="rfAllMsg" style="color:var(--text-secondary)"></span>
          <span id="rfAllPct" style="color:var(--accent); font-weight:700"></span>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="rfAllBar" style="width:0%"></div></div>
      </div>
      <div style="font-size:11px; color:var(--text-dim); margin-top:8px">
        โครงในไฟล์ zip: <code>&lt;ชุด&gt;/&lt;ชื่อตัว&gt;/…</code> เช่น <code>ranger/kappa/…</code>, <code>ranger(2)/anya+yor/…</code> — รวมทุกชุดทุกเครื่องไว้ในไฟล์เดียว
      </div>
    </div>` : ''}
    ${pickPanel}
    <h3 style="margin:24px 0 12px; font-size:14px; color:var(--text-secondary)">รวมรายชื่อ — ${_rfGroup === 'ALL' ? 'ทุกชุดรวมกัน' : 'เฉพาะชุด ' + escHtml(_rfGroup)}${_rfPick.size ? ' <span style="color:var(--success)">· กรองอยู่ ' + _rfPick.size + ' ตัว</span>' : ''}</h3>
    <div class="hero-grid big">${nameCards}</div>
    <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin:24px 0 12px">
      <h3 style="margin:0; font-size:14px; color:var(--text-secondary); flex:1">แยกตามโฟลเดอร์ (combo) — 1 ไฟล์ในโฟลเดอร์ = 1 id · โฟลเดอร์ที่มี 2 ชื่อนับเป็นชุดเดียว เช่น kikoru+Kafka</h3>
      ${rfSortSelectHtml()}
    </div>
    ${comboPager}
    <div class="hero-grid big">${comboCards}</div>
    ${combos.length > RF_PER_PAGE ? comboPager : ''}
    <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px; margin:24px 0 12px">
      <h3 style="margin:0; font-size:14px; color:var(--text-secondary)">รายเครื่อง — จำนวนไฟล์แต่ละชุด <span style="color:var(--text-dim); font-weight:400">(โหลดเฉพาะเครื่องจะได้ไฟล์ <code>ชื่อเครื่อง.zip</code>)</span></h3>
      <label style="display:flex; align-items:center; gap:8px; font-size:12px; cursor:pointer">
        <input type="checkbox" id="rfPcMove" ${_rfMoveChecked ? 'checked' : ''} onchange="_rfMoveChecked=this.checked; _syncMoveCheck(this.checked, ['rfAllMove'])" style="width:auto">
        <span>ติ๊ก = <b style="color:var(--danger)">ย้ายออกมา</b> (ลบต้นทางหลังโหลดสำเร็จ) · ไม่ติ๊ก = <b style="color:var(--success)">คัดลอก</b></span>
      </label>
    </div>
    <div class="agent-stats">${agentRows}</div>
  `;

  // พิมพ์ค้นหาแล้วหน้าถูกวาดใหม่ ช่องค้นหาจะเสียโฟกัส ต้องคืนโฟกัส+ตำแหน่งเคอร์เซอร์ให้พิมพ์ต่อได้
  if (_rfQ) {
    const box = document.getElementById('rfSearch');
    if (box) { box.focus(); box.setSelectionRange(box.value.length, box.value.length); }
  }
  if (_rfPickQ) rfSetPickQ(_rfPickQ);   // คงคำค้นในกล่องติ๊กไว้หลังวาดใหม่
}

function filterRangerCards(q) {
  q = (q || '').trim().toLowerCase();
  let shown = 0;
  document.querySelectorAll('.rg-card').forEach(card => {
    const match = !q || (card.dataset.name || '').toLowerCase().includes(q);
    card.style.display = match ? '' : 'none';
    if (match) shown++;
  });
  const nr = document.getElementById('rangerNoResult');
  if (nr) nr.style.display = shown === 0 ? '' : 'none';
}

// ═══════════════════════════════════════════════════════════
//  VPN (WireGuard) ของบอท LGR — ลบ/สร้างไฟล์ที่ server แล้วกระจายให้แต่ละเครื่อง
// ═══════════════════════════════════════════════════════════
function wgReq(agentId, sub, extra, waitMs) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v || {}); } };
    const onSent = (data) => {
      if (!data || !data.request_id) { done({ error: (data && data.error) || 'ส่งคำสั่งไม่ได้' }); return; }
      socket.once('response_' + data.request_id, (resp) => done(resp));
    };
    socket.once('request_sent', onSent);
    setTimeout(() => { socket.off('request_sent', onSent); done({ error: 'หมดเวลา (เครื่องไม่ตอบ)' }); }, waitMs || 45000);
    if (sub === 'update') socket.emit('request_self_update', { agent_id: agentId });
    else socket.emit('request_wg', Object.assign({ agent_id: agentId, sub: sub }, extra || {}));
  });
}

function openWgDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const agents = (agentsData || []).slice().sort((a, b) =>
    String(a.name || a.hostname || a.agent_id).localeCompare(String(b.name || b.hostname || b.agent_id), undefined, { numeric: true }));
  window._wgAgents = agents;
  if (!agents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }
  const rows = agents.map((a, i) => `<div class="wg-card on" id="wg_c_${i}"
       onmousedown="wgDown(event, ${i})" onmouseenter="wgEnter(${i})"
       title="กดที่การ์ด (ตรงไหนก็ได้) เพื่อติ๊ก · ลากข้ามการ์ดเพื่อติ๊กรวด · Shift+กด = เลือกเป็นช่วง">
      <div class="wg-top">
        <input type="checkbox" class="wg-chk" data-i="${i}" checked tabindex="-1">
        <span class="wg-nm" title="${escAttr(a.name || a.hostname || a.agent_id)}">🖥️ ${escHtml(a.name || a.hostname || a.agent_id)}</span>
        <span class="wg-no" id="wg_m_${i}">-</span>
      </div>
      <div class="wg-st" id="wg_st_${i}">กด "โหลดสถานะ"</div>
    </div>`).join('');
  content.innerHTML = `
    <div class="pick-panel" style="margin-bottom:14px">
      <div class="pick-head"><span class="pick-title">🔐 VPN แยกจอ (WireGuard) — บอท LGR (โฟลเดอร์ main/wg)</span></div>
      <div id="wgInfo" style="font-size:12px; margin-bottom:10px; color:var(--text-dim)">กำลังโหลดข้อมูล server...</div>
      <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center; font-size:13px">
        <label style="display:flex; align-items:center; gap:5px" title="จำนวนอีมูเลเตอร์ MuMu ที่เปิดในคอม 1 เครื่อง">จอ MuMu ต่อคอม
          <input type="number" id="wgPer" min="1" max="2000" value="15" style="width:70px; padding:6px 8px"
                 oninput="wgCalc()" title="ใส่เท่าไหร่ก็ได้ ถ้าเกินจำนวนเซิร์ฟเวอร์ที่มี จะวนใช้ซ้ำแบบกระจายเท่ากัน"></label>
        <label style="display:flex; align-items:center; gap:5px" title="จำนวนคอมที่รันบอท (pc_1, pc_2 ...) - ใช้แบ่ง Key Pair">จำนวนคอม
          <input type="number" id="wgTotal" min="1" max="2000" value="${Math.max(30, agents.length)}" style="width:70px; padding:6px 8px"
                 oninput="wgCalc()"></label>
        <span id="wgCalcHint" style="font-size:12px; color:var(--text-dim)"></span>
        <button class="btn" onclick="wgTick(true)">☑️ ติ๊กทั้งหมด</button>
        <button class="btn" onclick="wgTick(false)">⬜ ไม่ติ๊ก</button>
        <button class="btn" onclick="wgRun('update')" title="agent เก่าจะขึ้น Unknown action: wg_manage - กดอันนี้ก่อน (ดึง agent.py ใหม่ + รีสตาร์ท)">⬆️ อัปเดต agent</button>
        <button class="btn" onclick="wgRun('status')">🔄 โหลดสถานะ</button>
        <button class="btn btn-danger" onclick="wgRun('delete')">🗑️ ลบ VPN ทั้งหมด (ที่ติ๊ก)</button>
        <button class="btn btn-primary" onclick="wgRun('regen')">✨ สร้างใหม่ + ส่ง (ที่ติ๊ก)</button>
      </div>
    </div>
    <div style="display:flex; align-items:center; gap:10px; margin:0 2px 8px">
      <h3 style="flex:1; font-size:13px; color:var(--text-secondary); margin:0">
        เครื่องทั้งหมด ${agents.length} เครื่อง <span style="color:var(--text-dim); font-weight:400">— กดที่การ์ดเพื่อติ๊ก · ลากข้ามการ์ดเพื่อติ๊กรวด · Shift+กด = เลือกเป็นช่วง</span></h3>
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาเครื่อง..." oninput="wgFilter(this.value)">
    </div>
    <div class="wg-grid">${rows}</div>
    <div id="wgNoResult" style="display:none; text-align:center; padding:30px; color:var(--text-dim)">🔍 ไม่พบเครื่อง</div>`;
  socket.once('wg_info_result', (r) => {
    const el = document.getElementById('wgInfo');
    if (!el) return;
    window._wgAssign = r.assign || {};
    window._wgServers = r.servers;        // ไว้คำนวณว่าจะซ้ำกี่เท่า
    window._wgShare = r.share || 1; window._wgSpare = (r.spare == null ? 2 : r.spare);
    wgCalc();
    el.innerHTML = `Key Pair ที่ server: <b>${r.keys}</b> อัน (วางไฟล์ .conf จาก Windscribe ไว้ที่ <code>${escHtml(r.keys_dir)}</code>) · เซิร์ฟเวอร์ Windscribe: <b>${escHtml(String(r.servers))}</b> · เลขเครื่องแจกไปแล้ว ${Object.keys(r.assign || {}).length} เครื่อง` +
      (r.keys ? '' : ' <span style="color:#f87171">— ยังไม่มี Key Pair สร้างไฟล์ไม่ได้</span>');
    (window._wgAgents || []).forEach((a, i) => {
      const m = (r.assign || {})[a.agent_id];
      const c = document.getElementById('wg_m_' + i);
      if (c) c.textContent = m ? ('#' + m) : '-';
    });
  });
  socket.emit('wg_info');
}

// บอกสดๆ ว่าตั้งค่านี้แล้วเซิร์ฟเวอร์จะถูกใช้ซ้ำกี่เท่า (ซ้ำได้ แต่กระจายเท่ากันทุกตัว)
function wgCalc() {
  const el = document.getElementById('wgCalcHint');
  if (!el) return;
  const per = parseInt((document.getElementById('wgPer') || {}).value || '0', 10) || 0;
  const tot = parseInt((document.getElementById('wgTotal') || {}).value || '0', 10) || 0;
  const srv = parseInt(window._wgServers, 10);
  if (!per || !tot || !srv) { el.textContent = ''; return; }
  // 1 IP ใช้ร่วมกัน share จอ (คนละกุญแจ) -> 1 เครื่องใช้ ceil(จอ/share) IP + สำรอง
  const share = parseInt(window._wgShare, 10) || 1;
  const spare = parseInt(window._wgSpare, 10) || 0;
  const each = Math.ceil(per / share) + spare;   // IP ต่อ 1 เครื่อง (รวมสำรอง)
  const want = tot * each;
  const head = `คอมละ ${per} จอ MuMu → ได้ ${each} ไฟล์ VPN (= ${each} IP: ใช้ ${Math.ceil(per / share)} + สำรอง ${spare}) · `;
  if (want <= srv) {
    el.innerHTML = `<span style="color:var(--success)">${head}รวม ${want}/${srv} IP · ไม่ซ้ำกันเลยทั้งระบบ</span>`;
  } else if (each <= srv) {
    el.innerHTML = `<span style="color:var(--success)">${head}</span>`
      + `<span style="color:var(--danger)">รวม ${want} > ${srv} IP · ข้ามเครื่องซ้ำ ~${(want / srv).toFixed(1)} เท่า (ลดจอ MuMu ต่อคอม/จำนวนคอม)</span>`;
  } else {
    el.innerHTML = `<span style="color:var(--danger)">${head}เกิน ${srv} IP ที่มี · ในเครื่องเดียวกันจะซ้ำ</span>`;
  }
}

function wgSyncCard(i) {
  const chk = document.querySelector('.wg-chk[data-i="' + i + '"]');
  const card = document.getElementById('wg_c_' + i);
  if (!chk || !card) return;
  card.classList.toggle('off', !chk.checked);
  card.classList.toggle('on', chk.checked);
}
function wgTick(on) {
  document.querySelectorAll('.wg-chk').forEach(c => { c.checked = on; wgSyncCard(c.dataset.i); });
}

// ── ติ๊กเครื่อง: กดตรงไหนของการ์ดก็ได้ · ลากข้ามการ์ด · Shift+กด = เลือกเป็นช่วง ──
let _wgDrag = false;      // กำลังลากอยู่ไหม
let _wgPaint = null;      // ลากแล้วจะตั้งเป็นติ๊ก (true) หรือเอาออก (false)
let _wgLast = null;       // การ์ดที่กดล่าสุด ไว้ใช้กับ Shift

function wgSet(i, on) {
  const chk = document.querySelector('.wg-chk[data-i="' + i + '"]');
  if (!chk || chk.checked === on) return;
  chk.checked = on;
  wgSyncCard(i);
}

function wgDown(ev, i) {
  if (ev.button !== 0) return;                 // เอาเฉพาะคลิกซ้าย
  ev.preventDefault();                         // กันลากแล้วไปไฮไลต์ตัวหนังสือ
  const chk = document.querySelector('.wg-chk[data-i="' + i + '"]');
  if (!chk) return;

  if (ev.shiftKey && _wgLast !== null) {
    // Shift+กด = ตั้งทั้งช่วงจากการ์ดก่อนหน้าถึงการ์ดนี้ ให้เป็นค่าตรงข้ามของการ์ดนี้
    const on = !chk.checked;
    const [a, b] = _wgLast < i ? [_wgLast, i] : [i, _wgLast];
    for (let k = a; k <= b; k++) wgSet(k, on);
    _wgPaint = on;
  } else {
    _wgPaint = !chk.checked;
    wgSet(i, _wgPaint);
  }
  _wgLast = i;
  _wgDrag = true;
}

function wgEnter(i) {
  if (_wgDrag && _wgPaint !== null) wgSet(i, _wgPaint);   // ลากผ่าน = ทาค่าเดิมต่อ
}

// ปล่อยเมาส์ที่ไหนก็จบการลาก (ลากออกนอกกริดแล้วปล่อยก็ต้องหยุด)
document.addEventListener('mouseup', () => { _wgDrag = false; });
function wgFilter(q) {
  q = (q || '').trim().toLowerCase();
  let shown = 0;
  document.querySelectorAll('.wg-card').forEach(card => {
    const nm = (card.querySelector('.wg-nm') || {}).textContent || '';
    const hit = !q || nm.toLowerCase().includes(q);
    card.style.display = hit ? '' : 'none';
    if (hit) shown++;
  });
  const nr = document.getElementById('wgNoResult');
  if (nr) nr.style.display = shown === 0 ? '' : 'none';
}

async function wgRun(sub) {
  const agents = window._wgAgents || [];
  const picked = [...document.querySelectorAll('.wg-chk')].filter(c => c.checked).map(c => +c.dataset.i);
  if (!picked.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'error'); return; }
  const per = parseInt(document.getElementById('wgPer').value || '15', 10);
  const total = parseInt(document.getElementById('wgTotal').value || '30', 10);
  if (sub === 'delete' && !confirm(`ลบไฟล์ VPN ทั้งหมดใน ${picked.length} เครื่อง?`)) return;
  if (sub === 'regen' && !confirm(`สร้างไฟล์ VPN ใหม่ ${per} จอ/เครื่อง แล้วส่งให้ ${picked.length} เครื่อง? (ไฟล์เดิมจะถูกแทนที่)`)) return;
  // ยิงทีละเครื่อง (wgReq ดัก request_sent แบบ once ห้ามขนาน)
  for (const i of picked) {
    const a = agents[i];
    const cell = document.getElementById('wg_st_' + i);
    if (cell) cell.innerHTML = '⏳ กำลังทำ...';
    const r = await wgReq(a.agent_id, sub, { per: per, total: total });
    if (!cell) continue;
    if (r.error) { cell.innerHTML = `<span style="color:#f87171">❌ ${escHtml(r.error)}</span>`; continue; }
    if (sub === 'update') cell.innerHTML = r.updated ? '⬆️ อัปเดตแล้ว กำลังรีสตาร์ท (รอ ~10 วิ แล้วกดโหลดสถานะ)' : '✅ agent เป็นตัวล่าสุดแล้ว';
    else if (sub === 'status') cell.innerHTML = `<span style="color:var(--text-dim)">${escHtml(r.folder || '')}</span> → ` + `✅ มี ${r.count} ไฟล์` + (r.managed ? ' (จาก server)' : ' (สร้างเอง/วางเอง)');
    else if (sub === 'delete') cell.innerHTML = `🗑️ ลบแล้ว ${r.removed} ไฟล์ <span style="color:var(--text-dim)">(${escHtml(r.folder || '')})</span>`;
    else {
      cell.innerHTML = `✨ ส่งแล้ว ${r.written} ไฟล์ (เครื่อง #${r.machine})`;
      const m = document.getElementById('wg_m_' + i); if (m) m.textContent = '#' + r.machine;
    }
  }
  toast('VPN: ทำครบ ' + picked.length + ' เครื่อง', 'success');
}

// ═══════════════════════════════════════════════════════════
//  PROXY SPLIT (LGR\main\proxy.txt) — แจกจ่ายแยกเครื่อง ห้ามซ้ำกัน
// ═══════════════════════════════════════════════════════════
function openProxyDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const agents = sortAgents(agentsData || []);
  window._pxAgents = agents;
  const rows = agents.map((a, i) => `<div class="wg-card on" id="px_c_${i}"
       onmousedown="pxDown(event, ${i})" onmouseenter="pxEnter(${i})"
       title="กดที่การ์ดเพื่อติ๊ก · ลากข้ามการ์ดเพื่อติ๊กรวด · Shift+กด = เลือกเป็นช่วง">
      <div class="wg-top">
        <input type="checkbox" class="px-chk" data-i="${i}" checked tabindex="-1">
        <span class="wg-nm" title="${escAttr(a.name || a.hostname || a.agent_id)}">🖥️ ${escHtml(a.name || a.hostname || a.agent_id)}</span>
        <span class="wg-no" id="px_m_${i}">-</span>
      </div>
      <div class="wg-st" id="px_st_${i}">รอส่งไฟล์ proxy.txt → LGR\\main\\proxy.txt</div>
    </div>`).join('');

  content.innerHTML = `
    <div class="pick-panel" style="margin-bottom:14px">
      <div class="pick-head"><span class="pick-title">🌐 Proxy Split → <code>LGR\\main\\proxy.txt</code> (แยกเครื่อง ห้ามซ้ำกัน)</span></div>
      <div id="pxInfo" style="font-size:12px; margin-bottom:10px; color:var(--text-dim)">กำลังโหลดข้อมูล proxy_split บน server...</div>

      <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin-bottom:10px">
        <div class="upload-zone" id="pxZone" onclick="document.getElementById('pxFile').click()" style="flex:1; min-width:260px; padding:14px 16px; margin:0">
          <div style="font-size:13px; font-weight:600">📥 ลากไฟล์ <code>pc_01.txt .. pc_25.txt</code> หรือ <code>.zip</code> มาวางที่นี่ (หรือคลิกเลือก)</div>
          <small style="color:var(--text-dim)">อัปโหลดเข้า <code>proxy_split</code> บน server แล้วแปลงเป็น <code>proxy.txt</code> ลงใน <code>LGR\\main\\proxy.txt</code> ของแต่ละเครื่องอัตโนมัติ</small>
        </div>
        <input type="file" id="pxFile" style="display:none" multiple accept=".txt,.zip">
        <div style="display:flex; flex-direction:column; gap:6px; font-size:12px">
          <label style="display:flex; align-items:center; gap:6px; cursor:pointer">
            <input type="checkbox" id="pxAutoPush" checked> ⚡ อัปโหลดเข้า server แล้วส่งลงเครื่องทันที
          </label>
          <label style="display:flex; align-items:center; gap:6px; cursor:pointer">
            <input type="checkbox" id="pxReplace" checked> ♻️ ล้างไฟล์เก่าใน proxy_split ก่อนอัปโหลด
          </label>
          <button class="btn" onclick="document.getElementById('pxSingleFile').click()" title="เลือก proxy.txt ไฟล์ใหญ่ไฟล์เดียว แล้วแบ่งให้แต่ละเครื่องอัตโนมัติ (ตัดซ้ำให้ด้วย)">✂️ แบ่งจาก proxy.txt ไฟล์เดียว (<span id="pxSplitNLabel">เครื่องละ 1000 IP</span>)</button>
          <input type="file" id="pxSingleFile" style="display:none" accept=".txt">
        </div>
      </div>

      <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center; font-size:13px">
        <select class="btn project-select" id="pxMatchMode" title="วิธีจับคู่ไฟล์กับเครื่อง">
          <option value="name_then_seq">🎯 จับคู่ตามชื่อเครื่อง (pc_01 ↔ pc_01.txt) + ที่เหลือเรียงลำดับ</option>
          <option value="name_only">🎯 เฉพาะชื่อเครื่องตรงกันเท่านั้น</option>
          <option value="seq_only">🔢 เรียงตามลำดับเครื่อง ↔ ไฟล์</option>
          <option value="broadcast">📢 ส่งเหมือนกันทุกเครื่อง (ใช้ไฟล์แรก → proxy.txt)</option>
        </select>
        <select class="btn project-select" id="pxSplitBy" onchange="pxUpdateSplitLabel()" title="รูปแบบการแบ่งเมื่อใช้ปุ่มแบ่งจาก proxy.txt ไฟล์เดียว">
          <option value="per_ip">เครื่องละ (IP)</option>
          <option value="count">แบ่งเป็น (ไฟล์)</option>
        </select>
        <input type="number" id="pxSplitVal" min="1" max="100000" value="1000" style="width:78px; padding:5px 8px" oninput="pxUpdateSplitLabel()" title="ใส่จำนวน IP ต่อเครื่อง (เช่น 1000) หรือจำนวนไฟล์">
        <button class="btn" onclick="pxTick(true)">☑️ ติ๊กทั้งหมด</button>
        <button class="btn" onclick="pxTick(false)">⬜ ไม่ติ๊ก</button>
        <button class="btn" onclick="pxDedupe()" title="ลบ proxy ที่ซ้ำกันข้ามไฟล์ใน proxy_split">🧹 ลบซ้ำข้ามไฟล์</button>
        <button class="btn btn-danger" onclick="pxClearSplit()" title="ลบไฟล์ทั้งหมดใน proxy_split บน server">🗑️ ล้าง proxy_split</button>
        <button class="btn btn-danger" onclick="pxDeleteRemote()" title="ลบไฟล์ LGR\main\proxy.txt บนเครื่องที่ติ๊ก">🗑️ ลบ proxy.txt ปลายทาง (ที่ติ๊ก)</button>
        <button class="btn btn-primary" onclick="pxPush()">🚀 ส่ง proxy.txt ลง LGR\\main (ที่ติ๊ก)</button>
      </div>
    </div>

    <div style="display:flex; align-items:center; gap:10px; margin:0 2px 8px">
      <h3 style="flex:1; font-size:13px; color:var(--text-secondary); margin:0">
        เครื่องทั้งหมด ${agents.length} เครื่อง <span style="color:var(--text-dim); font-weight:400">— กดที่การ์ดเพื่อติ๊ก · ลากข้ามการ์ดเพื่อติ๊กรวด · Shift+กด = เลือกเป็นช่วง</span></h3>
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาเครื่อง..." oninput="pxFilter(this.value)">
    </div>
    ${agents.length ? `<div class="wg-grid">${rows}</div>` : '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3><p>คุณยังสามารถอัปโหลดไฟล์เก็บไว้ใน <code>proxy_split</code> บน server รอไว้ก่อนได้</p></div>'}
    <div id="pxNoResult" style="display:none; text-align:center; padding:30px; color:var(--text-dim)">🔍 ไม่พบเครื่อง</div>`;

  const zone = document.getElementById('pxZone');
  const inp = document.getElementById('pxFile');
  inp.addEventListener('change', (e) => { pxUploadFiles(e.target.files); inp.value = ''; });
  zone.addEventListener('dragover', (e) => { e.preventDefault(); zone.classList.add('dragover'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('dragover'));
  zone.addEventListener('drop', (e) => { e.preventDefault(); zone.classList.remove('dragover'); pxUploadFiles(e.dataTransfer.files); });
  const singleInp = document.getElementById('pxSingleFile');
  singleInp.addEventListener('change', (e) => { pxUploadSingleSplit(e.target.files[0]); singleInp.value = ''; });

  pxRefreshInfo();
}

function pxRenderInfo(r) {
  const el = document.getElementById('pxInfo');
  if (!el) return;
  window._pxServerFiles = r.files || [];
  const dupWarn = r.dup_across_files > 0
    ? ` · <span style="color:var(--danger)">⚠️ พบ proxy ซ้ำข้ามไฟล์ ${r.dup_across_files} บรรทัด (กด "🧹 ลบซ้ำข้ามไฟล์" ได้)</span>`
    : (r.total_files > 0 ? ` · <span style="color:var(--success)">✅ ไม่มี proxy ซ้ำข้ามไฟล์</span>` : '');
  const preview = (r.files || []).slice(0, 8).map(f => `${escHtml(f.name)} (${f.lines})`).join(', ')
    + ((r.files || []).length > 8 ? ` ... (+${r.files.length - 8} ไฟล์)` : '');
  el.innerHTML = `โฟลเดอร์บน server: <code>${escHtml(r.dir || '')}</code> · มีไฟล์ <b>${r.total_files || 0}</b> ไฟล์ · รวม <b>${r.total_lines || 0}</b> บรรทัด${dupWarn}`
    + (preview ? `<div style="margin-top:4px; color:var(--text-secondary)">ไฟล์: ${preview}</div>` : '');
}

function pxRefreshInfo() {
  return new Promise((resolve) => {
    socket.once('proxy_info_result', (r) => { pxRenderInfo(r); resolve(r); });
    socket.emit('proxy_info');
  });
}

async function pxUploadFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const payloadFiles = [];
  for (const f of files) {
    const b64 = await readAsBase64(f);
    payloadFiles.push({ name: f.name, content_b64: b64 });
  }
  const replace = !!(document.getElementById('pxReplace') || {}).checked;
  const autoPush = !!(document.getElementById('pxAutoPush') || {}).checked;
  await new Promise((resolve) => {
    socket.once('proxy_info_result', (r) => { pxRenderInfo(r); resolve(r); });
    socket.emit('proxy_upload_split', { mode: 'files', files: payloadFiles, replace });
  });
  toast(`อัปโหลดเข้า proxy_split แล้ว ${payloadFiles.length} ไฟล์`, 'success');
  if (autoPush && (window._pxAgents || []).length) {
    await pxPush();
  }
}

function pxUpdateSplitLabel() {
  const by = (document.getElementById('pxSplitBy') || {}).value || 'per_ip';
  const valEl = document.getElementById('pxSplitVal');
  if (valEl && !valEl.dataset.userEdited) {
    valEl.value = by === 'per_ip' ? 1000 : Math.max(25, (window._pxAgents || []).length || 25);
  }
  const v = parseInt((valEl || {}).value || '1000', 10) || 1000;
  const lbl = document.getElementById('pxSplitNLabel');
  if (lbl) lbl.textContent = by === 'per_ip' ? `เครื่องละ ${v} IP` : `${v} ไฟล์`;
}

async function pxUploadSingleSplit(file) {
  if (!file) return;
  const b64 = await readAsBase64(file);
  const by = (document.getElementById('pxSplitBy') || {}).value || 'per_ip';
  const val = parseInt((document.getElementById('pxSplitVal') || {}).value || '1000', 10) || 1000;
  const autoPush = !!(document.getElementById('pxAutoPush') || {}).checked;
  const payload = { mode: 'split_single', content_b64: b64, prefix: 'pc_' };
  if (by === 'per_ip') payload.per_machine = val;
  else payload.count = val;
  let info = null;
  await new Promise((resolve) => {
    socket.once('proxy_info_result', (r) => { info = r; pxRenderInfo(r); resolve(r); });
    socket.emit('proxy_upload_split', payload);
  });
  const nFiles = (info && info.total_files) || 0;
  toast(by === 'per_ip' ? `แบ่ง ${file.name} เครื่องละ ${val} IP ได้ ${nFiles} ไฟล์ (ตัดซ้ำแล้ว)` : `แบ่ง ${file.name} เป็น ${nFiles} ไฟล์ (ตัดซ้ำแล้ว)`, 'success');
  if (autoPush && (window._pxAgents || []).length) {
    await pxPush();
  }
}

async function pxDeleteRemote() {
  const agents = window._pxAgents || [];
  const pickedIdx = [...document.querySelectorAll('.px-chk')].filter(c => c.checked).map(c => +c.dataset.i);
  if (!pickedIdx.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'error'); return; }
  if (!confirm(`ลบไฟล์ LGR\\main\\proxy.txt ใน ${pickedIdx.length} เครื่อง?`)) return;

  let delOk = 0, notFound = 0, errCnt = 0;
  await pMap(pickedIdx, async (i) => {
    const a = agents[i];
    const cell = document.getElementById('px_st_' + i);
    const badge = document.getElementById('px_m_' + i);
    let base = buBasePath(a, 'main');
    if (!base) {
      for (const p of (a.allowed_paths || [])) {
        if (String(p).toLowerCase().includes('main')) { base = String(p).replace(/[\\\/]+$/, ''); break; }
      }
    }
    if (!base) {
      errCnt++;
      if (cell) cell.innerHTML = '<span style="color:var(--danger)">❌ ไม่พบโฟลเดอร์ main ใน allowed_paths</span>';
      return;
    }
    const sep = base.includes('\\') ? '\\' : '/';
    const target = base + sep + 'proxy.txt';
    if (cell) cell.innerHTML = '⏳ กำลังลบ proxy.txt...';
    const r = await agentCall(a.agent_id, 'request_delete_many', { paths: [target] });
    if (r.deleted > 0) {
      delOk++;
      if (badge) badge.textContent = 'ลบแล้ว';
      if (cell) cell.innerHTML = '<span style="color:var(--success)">🗑️ ลบ LGR\\main\\proxy.txt แล้ว</span>';
    } else if ((r.errors || []).some(e => String(e).includes('ไม่พบ'))) {
      notFound++;
      if (badge) badge.textContent = 'ว่าง';
      if (cell) cell.innerHTML = '<span style="color:var(--text-dim)">ℹ️ ไม่มี proxy.txt อยู่แล้ว</span>';
    } else {
      errCnt++;
      const msg = (r.errors && r.errors[0]) || r.error || 'ลบไม่สำเร็จ';
      if (cell) cell.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(msg)}</span>`;
    }
  });
  toast(`ลบ proxy.txt ปลายทาง: ลบแล้ว ${delOk}, ไม่มีไฟล์ ${notFound}, ผิดพลาด ${errCnt}`, errCnt ? 'error' : 'success');
}

async function pxDedupe() {
  await new Promise((resolve) => {
    socket.once('proxy_info_result', (r) => { pxRenderInfo(r); resolve(r); });
    socket.emit('proxy_dedupe_split');
  });
  toast('ลบ proxy ซ้ำข้ามไฟล์เรียบร้อยแล้ว', 'success');
}

async function pxClearSplit() {
  if (!confirm('ลบไฟล์ .txt ทั้งหมดใน proxy_split บน server?')) return;
  await new Promise((resolve) => {
    socket.once('proxy_info_result', (r) => { pxRenderInfo(r); resolve(r); });
    socket.emit('proxy_clear_split');
  });
  toast('ล้าง proxy_split แล้ว', 'success');
}

function pxSyncCard(i) {
  const chk = document.querySelector('.px-chk[data-i="' + i + '"]');
  const card = document.getElementById('px_c_' + i);
  if (!chk || !card) return;
  card.classList.toggle('off', !chk.checked);
  card.classList.toggle('on', chk.checked);
}
function pxTick(on) {
  document.querySelectorAll('.px-chk').forEach(c => { c.checked = on; pxSyncCard(c.dataset.i); });
}
let _pxDrag = false, _pxPaint = null, _pxLast = null;
function pxSet(i, on) {
  const chk = document.querySelector('.px-chk[data-i="' + i + '"]');
  if (!chk || chk.checked === on) return;
  chk.checked = on;
  pxSyncCard(i);
}
function pxDown(ev, i) {
  if (ev.button !== 0) return;
  ev.preventDefault();
  const chk = document.querySelector('.px-chk[data-i="' + i + '"]');
  if (!chk) return;
  if (ev.shiftKey && _pxLast !== null) {
    const on = !chk.checked;
    const [a, b] = _pxLast < i ? [_pxLast, i] : [i, _pxLast];
    for (let k = a; k <= b; k++) pxSet(k, on);
    _pxPaint = on;
  } else {
    _pxPaint = !chk.checked;
    pxSet(i, _pxPaint);
  }
  _pxLast = i;
  _pxDrag = true;
}
function pxEnter(i) {
  if (_pxDrag && _pxPaint !== null) pxSet(i, _pxPaint);
}
document.addEventListener('mouseup', () => { _pxDrag = false; });

function pxFilter(q) {
  q = (q || '').trim().toLowerCase();
  let shown = 0;
  document.querySelectorAll('.wg-card').forEach(card => {
    if (!String(card.id || '').startsWith('px_c_')) return;
    const nm = (card.querySelector('.wg-nm') || {}).textContent || '';
    const hit = !q || nm.toLowerCase().includes(q);
    card.style.display = hit ? '' : 'none';
    if (hit) shown++;
  });
  const nr = document.getElementById('pxNoResult');
  if (nr) nr.style.display = shown === 0 ? '' : 'none';
}

async function pxPush() {
  const agents = window._pxAgents || [];
  const pickedIdx = [...document.querySelectorAll('.px-chk')].filter(c => c.checked).map(c => +c.dataset.i);
  if (!pickedIdx.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'error'); return; }
  const pickedAgents = pickedIdx.map(i => agents[i]).filter(Boolean);
  const matchMode = (document.getElementById('pxMatchMode') || {}).value || 'name_then_seq';

  const res = await new Promise((resolve) => {
    socket.once('proxy_push_plan', resolve);
    socket.emit('proxy_prepare_push', {
      agents: pickedAgents.map(a => ({ agent_id: a.agent_id, name: a.name, hostname: a.hostname })),
      match_mode: matchMode,
    });
  });

  const plan = (res && res.plan) || {};
  const stats = (res && res.stats) || {};
  if (!stats.total_files) {
    toast('ยังไม่มีไฟล์ใน proxy_split บน server', 'error');
    return;
  }

  let okCount = 0, errCount = 0, skipCount = 0;
  await pMap(pickedIdx, async (i) => {
    const a = agents[i];
    const item = plan[a.agent_id];
    const badge = document.getElementById('px_m_' + i);
    const cell = document.getElementById('px_st_' + i);
    if (!item) {
      skipCount++;
      if (badge) badge.textContent = 'ข้าม';
      if (cell) cell.innerHTML = '<span style="color:var(--warning)">⚠️ ไม่มีไฟล์เหลือ (ไม่ส่งซ้ำ)</span>';
      return;
    }
    if (item.error) {
      errCount++;
      if (cell) cell.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(item.error)}</span>`;
      return;
    }
    if (badge) badge.textContent = item.source_file;
    if (cell) cell.innerHTML = `⏳ กำลังส่ง <b>${escHtml(item.source_file)}</b> → <code>LGR\\main\\proxy.txt</code> (${item.lines} บรรทัด)...`;
    try {
      await uploadToInput(a.agent_id, 'proxy.txt', item.size, item.b64, 'main', '.', (pct) => {
        if (cell) cell.innerHTML = `⏳ กำลังส่ง <b>${escHtml(item.source_file)}</b> → <code>proxy.txt</code> (${Math.round(pct)}%)`;
      });
      okCount++;
      if (cell) cell.innerHTML = `<span style="color:var(--success)">✅ ส่งแล้ว: ${escHtml(item.source_file)} → <b>LGR\\main\\proxy.txt</b> (${item.lines} บรรทัด)</span>`;
    } catch (e) {
      errCount++;
      if (cell) cell.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(e.message || String(e))}</span>`;
    }
  });
  toast(`ส่ง proxy.txt เสร็จ: สำเร็จ ${okCount}, ข้าม ${skipCount}, ผิดพลาด ${errCount}`, errCount ? 'error' : 'success');
}

// ═══════════════════════════════════════════════════════════
//  MuMu Player 12 — เปิด/ปิด instance รายเครื่อง
// ═══════════════════════════════════════════════════════════
function mumuReq(agentId, sub, indices, opts, waitMs) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v || {}); } };
    const onSent = (data) => { socket.once('response_' + data.request_id, (resp) => done(resp)); };
    socket.once('request_sent', onSent);
    // งานบางอย่าง (ตั้งค่าจอ/รีสตาร์ทหลายสิบจอ) ใช้เวลานาน — ส่ง waitMs ยาวๆ มาได้
    setTimeout(() => { socket.off('request_sent', onSent); done({ error: 'หมดเวลา (เครื่องไม่ตอบ)' }); }, waitMs || 45000);
    socket.emit('request_mumu', Object.assign(
      { agent_id: agentId, sub: sub, indices: indices || [] }, opts || {}));
  });
}
// ตั้งค่าจอ MuMu อาจต้องรีสตาร์ทหลายสิบจอ ให้รอได้นานถึง 10 นาที ไม่ต้องรีบตัดว่า "เครื่องไม่ตอบ"
const MM_DISPLAY_WAIT = 600000;

// จำนวนคอลัมน์ที่ผู้ใช้พิมพ์ไว้ในแถบเครื่องมือ (ว่าง = ให้เครื่องลูกคำนวณเอง)
function mumuCols() {
  const el = document.getElementById('mmCols');
  const v = parseInt((el && el.value) || '0', 10);
  return (isNaN(v) || v < 1) ? 0 : v;
}
function mumuGap() {
  const el = document.getElementById('mmGap');
  const v = parseInt((el && el.value) || '0', 10);
  return (isNaN(v) || v < 0) ? 0 : v;
}

// ความกว้างต่อจอ (px) 0 = ยืดเต็มจอ
// จำค่าที่เลือกไว้ ปุ่มลัดบนแถบบนสุดจะได้ใช้ค่าเดียวกันแม้ไม่ได้เปิดหน้า MuMu
const MM_SIZE_KEY = 'mumuCellWidth';
function mumuSize() {
  const el = document.getElementById('mmSize');
  if (el) return parseInt(el.value, 10) || 0;
  const saved = parseInt(localStorage.getItem(MM_SIZE_KEY) || '', 10);
  return isNaN(saved) ? 260 : saved;      // ไม่เคยเลือก = จอเล็ก 260px
}
function mumuSizeChanged() {
  const el = document.getElementById('mmSize');
  if (el) localStorage.setItem(MM_SIZE_KEY, el.value);
}

// ── ตั้งค่าจอ MuMu (ความละเอียด / FPS / CPU / RAM) ───────────
const MD_KEY = 'mumuDisplayCfg';
function mmDispCfg() {
  let c = {};
  try { c = JSON.parse(localStorage.getItem(MD_KEY) || '{}') || {}; } catch (e) {}
  return { width: c.width || '', height: c.height || '', dpi: c.dpi || '',
           fps: c.fps || '', cpu: c.cpu || '', ram: c.ram || '',
           root: c.root === '1' || c.root === '0' ? c.root : '',   // '' = ไม่แตะ, '1' = เปิด, '0' = ปิด
           renderer: c.renderer === 'vk' || c.renderer === 'dx' ? c.renderer : '',  // '' = ไม่แตะ
           keepalive: c.keepalive === '1' || c.keepalive === '0' ? c.keepalive : '',  // App running: '' = ไม่แตะ
           restart: c.restart !== false };
}
function mmDispSave() {
  const g = (id) => (document.getElementById(id) || {}).value || '';
  const r = document.getElementById('mdRestart');
  try {
    localStorage.setItem(MD_KEY, JSON.stringify({
      width: g('mdW'), height: g('mdH'), dpi: g('mdDpi'),
      fps: g('mdFps'), cpu: g('mdCpu'), ram: g('mdRam'),
      root: g('mdRoot'), renderer: g('mdRenderer'), keepalive: g('mdKeep'),
      restart: r ? r.checked : true,
    }));
  } catch (e) {}
}

// ช่องที่ปล่อยว่าง -> null เพื่อบอก agent ว่า "ไม่ต้องแตะค่านี้"
function mmDispPayload() {
  const num = (id) => {
    const v = parseInt(((document.getElementById(id) || {}).value || '').trim(), 10);
    return isNaN(v) ? null : v;
  };
  const r = document.getElementById('mdRestart');
  const rootV = (document.getElementById('mdRoot') || {}).value || '';
  // root: '1' = เปิด(true), '0' = ปิด(false), '' = ไม่แตะ(null)
  const root = rootV === '1' ? true : (rootV === '0' ? false : null);
  const rendV = (document.getElementById('mdRenderer') || {}).value || '';
  // renderer: 'vk' = Vulkan, 'dx' = DirectX, '' = ไม่แตะ(null)
  const renderer = (rendV === 'vk' || rendV === 'dx') ? rendV : null;
  const keepV = (document.getElementById('mdKeep') || {}).value || '';
  // App running: '1' = เปิด(true), '0' = ปิด(false), '' = ไม่แตะ(null)
  const keepalive = keepV === '1' ? true : (keepV === '0' ? false : null);
  return { width: num('mdW'), height: num('mdH'), dpi: num('mdDpi'),
           fps: num('mdFps'), cpu: num('mdCpu'), ram: num('mdRam'),
           root: root, renderer: renderer, keepalive: keepalive,
           restart: r ? r.checked : true };
}

// ความละเอียดต้องครบ 3 ช่องถึงจะนับ ไม่งั้นตั้งครึ่งๆ กลางๆ แล้วจอเพี้ยน
function mmDispEmpty(p) {
  const hasRes = p.width && p.height && p.dpi;
  return !hasRes && !p.fps && !p.cpu && !p.ram && p.root === null && !p.renderer && p.keepalive === null;
}

async function mmDisplay(i) {
  const a = (window._mumuAgents || [])[i];
  if (!a) return;
  const p = mmDispPayload();
  if (mmDispEmpty(p)) { toast('ยังไม่ได้ใส่ค่าที่จะตั้ง (ความละเอียดต้องครบ 3 ช่อง)', 'info'); return; }
  mmDispSave();
  const status = document.getElementById('mm_status_' + i);
  const picked = [...document.querySelectorAll('.mm_chk_' + i + ':checked')].map(c => c.value);
  status.innerHTML = '<span style="color:var(--accent)">⏳ กำลังตั้งค่าจอ... (หลายจออาจใช้เวลาสักครู่ อย่าเพิ่งปิดหน้า)</span>';
  const res = await mumuReq(a.agent_id, 'display', picked, p, MM_DISPLAY_WAIT);
  if (res.error) { status.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`; return; }
  const rs = res.restarted && res.restarted.length ? ` · รีจอ ${res.restarted.length} จอ` : '';
  const er = res.errors && res.errors.length ? ` <span style="color:var(--warning)">(${res.errors.length} จอพลาด)</span>` : '';
  status.innerHTML = `<span style="color:#22c55e">✅ ตั้ง ${res.count}/${res.total} จอ — ${escHtml(res.applied || '')}${rs}</span>${er}`;
}

async function mmDisplayAll() {
  const list = window._mumuAgents || [];
  if (!list.length) { toast('ยังไม่มีเครื่องลูกออนไลน์', 'info'); return; }
  const p = mmDispPayload();
  if (mmDispEmpty(p)) { toast('ยังไม่ได้ใส่ค่าที่จะตั้ง (ความละเอียดต้องครบ 3 ช่อง)', 'info'); return; }
  mmDispSave();
  const bits = [];
  if (p.width && p.height && p.dpi) bits.push(`${p.width}x${p.height} dpi ${p.dpi}`);
  if (p.fps) bits.push(`${p.fps} FPS`);
  if (p.cpu) bits.push(`CPU ${p.cpu} core`);
  if (p.ram) bits.push(`RAM ${p.ram} GB`);
  if (p.root !== null) bits.push(p.root ? 'เปิด root' : 'ปิด root');
  if (p.renderer) bits.push(p.renderer === 'vk' ? 'Vulkan' : 'DirectX');
  if (p.keepalive !== null) bits.push(p.keepalive ? 'เปิด App running' : 'ปิด App running');
  if (!confirm(`⚙️ ตั้งค่าจอทุกจอ บน ${list.length} เครื่อง ?\n${bits.join(' · ')}`
      + (p.restart ? '\nจอที่เปิดอยู่จะถูกรีสตาร์ทให้อัตโนมัติ' : ''))) return;
  const n = list.length;
  // ทำทีละเครื่อง (กัน request ชนกัน) — restart จอเยอะๆ ช้า จึงมี progress bar + ตั้ง "รอคิว"
  // ทุกเครื่องตั้งแต่แรก จะได้เห็นว่าที่เหลือกำลังต่อคิว ไม่ใช่ค้าง
  for (let i = 0; i < n; i++) {
    const st = document.getElementById('mm_status_' + i);
    if (st) st.innerHTML = '<span style="color:var(--text-dim)">⏳ รอคิว...</span>';
  }
  let ok = 0, fail = 0, totalScr = 0;
  mmProgress(`⚙️ กำลังตั้งค่าจอ... 0/<b>${n}</b> เครื่อง`, 0);
  for (let i = 0; i < n; i++) {
    const nm = list[i].name || list[i].hostname || list[i].agent_id;
    const st = document.getElementById('mm_status_' + i);
    if (st) st.innerHTML = '<span style="color:var(--accent)">⏳ กำลังตั้งค่า...</span>';
    mmProgress(`⚙️ กำลังตั้งค่า <b>${escHtml(nm)}</b> ... (เสร็จ ${i}/<b>${n}</b> เครื่อง · รวม ${totalScr} จอ)`,
               Math.round(i * 100 / n));
    const res = await mumuReq(list[i].agent_id, 'display', [], p, MM_DISPLAY_WAIT);
    if (res.error) {
      fail++;
      if (st) st.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`;
    } else {
      ok++; totalScr += (res.count || 0);
      const rs = res.restarted && res.restarted.length ? ` · รีจอ ${res.restarted.length}` : '';
      const er = res.errors && res.errors.length ? ` <span style="color:var(--warning)">(${res.errors.length} พลาด)</span>` : '';
      if (st) st.innerHTML = `<span style="color:#22c55e">✅ ตั้ง ${res.count}/${res.total} จอ${rs}</span>${er}`;
    }
    const last = (i + 1 === n);
    mmProgress(`⚙️ ตั้งค่าแล้ว <b>${i + 1}</b>/<b>${n}</b> เครื่อง · รวม <b>${totalScr}</b> จอ`
                 + (fail ? ` · <span style="color:var(--danger)">พลาด ${fail}</span>` : ''),
               Math.round((i + 1) * 100 / n),
               last ? (fail ? 'var(--warning)' : 'var(--success)') : 'var(--accent)');
  }
  toast(`ตั้งค่าจอเสร็จ ${ok}/${n} เครื่อง (รวม ${totalScr} จอ)`, ok === n ? 'success' : 'info');
  setTimeout(mmProgressHide, 9000);
}

// ── พับทุกแอป / เรียงจอ MuMu ────────────────────────────────
async function mumuMinimize(i) {
  const a = (window._mumuAgents || [])[i];
  if (!a) return;
  const status = document.getElementById('mm_status_' + i);
  status.innerHTML = '<span style="color:var(--accent)">⏳ กำลังพับหน้าต่าง...</span>';
  const res = await mumuReq(a.agent_id, 'minimize_all', []);
  const warp = res.warp_closed ? ` · ปิดหน้าต่าง Cloudflare ${res.warp_closed}` : '';
  status.innerHTML = res.error
    ? `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`
    : `<span style="color:#22c55e">✅ พับทุกแอปแล้ว${warp}</span>`;
}

// ── วิธีเรียงจอ: 'mumu' = ปุ่ม Arrange ของ MuMu เอง (MuMuManager sort) — ค่าเริ่มต้น
//                'grid' = เรียงตารางเองตาม ขนาดจอ/คอลัมน์/ห่าง (แบบเดิม)
const MM_ARR_KEY = 'mumuArrMode';
function mumuArrMode() {
  const el = document.getElementById('mmArrMode');
  let v = el ? el.value : '';
  if (!v) { try { v = localStorage.getItem(MM_ARR_KEY) || ''; } catch (e) {} }
  return v === 'grid' ? 'grid' : 'mumu';
}
function mumuArrModeChanged() {
  try { localStorage.setItem(MM_ARR_KEY, mumuArrMode()); } catch (e) {}
  // ช่องขนาด/คอลัมน์/ห่าง ใช้เฉพาะแบบตาราง — หรี่ไว้ตอนใช้ Arrange ของ MuMu
  const dim = mumuArrMode() === 'mumu';
  ['mmSize', 'mmCols', 'mmGap'].forEach(id => { const e = document.getElementById(id); if (e) e.style.opacity = dim ? '0.45' : '1'; });
}
function mumuArrOpts() {
  return { mode: mumuArrMode(), cols: mumuCols(), gap: mumuGap(), size: mumuSize() };
}
function mumuArrText(res) {
  if (res.mode === 'mumu') return `✅ เรียงด้วย Arrange ของ MuMu (${res.count} จอ)`;
  const cell = (res.cell && res.cell.length === 2) ? ` (จอละ ${res.cell[0]}×${res.cell[1]})` : '';
  return `✅ เรียง ${res.count}/${res.total} จอ เป็น ${res.cols}×${res.rows}${cell}`;
}

async function mumuArrange(i) {
  const a = (window._mumuAgents || [])[i];
  if (!a) return;
  const status = document.getElementById('mm_status_' + i);
  status.innerHTML = '<span style="color:var(--accent)">⏳ กำลังเรียงจอ...</span>';
  const res = await mumuReq(a.agent_id, 'arrange', [], mumuArrOpts());
  if (res.error) { status.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`; return; }
  const warn = (res.errors && res.errors.length)
    ? ` <span style="color:var(--warning)">(${res.errors.length} จอย้ายไม่ได้)</span>` : '';
  const skip = (res.skipped && res.skipped.length)
    ? ` <span style="color:var(--text-dim)">· ข้ามตัวจัดการ ${res.skipped.length} หน้าต่าง</span>` : '';
  status.innerHTML = `<span style="color:#22c55e">${mumuArrText(res)}</span>${warn}${skip}`;
}

async function mumuMinimizeAll() {
  const list = window._mumuAgents || [];
  if (!list.length) return;
  toast(`กำลังพับทุกแอปบน ${list.length} เครื่อง...`, 'info');
  let ok = 0;
  for (let i = 0; i < list.length; i++) {
    const res = await mumuReq(list[i].agent_id, 'minimize_all', []);
    if (!res.error) ok++;
  }
  toast(`พับทุกแอปแล้ว ${ok}/${list.length} เครื่อง`, ok === list.length ? 'success' : 'info');
}

async function mumuArrangeAll() {
  const list = window._mumuAgents || [];
  if (!list.length) return;
  const opts = mumuArrOpts();
  toast(`กำลังเรียงจอบน ${list.length} เครื่อง...`, 'info');
  let ok = 0;
  for (let i = 0; i < list.length; i++) {
    const res = await mumuReq(list[i].agent_id, 'arrange', [], opts);
    const st = document.getElementById('mm_status_' + i);
    if (res.error) {
      if (st) st.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`;
    } else {
      ok++;
      if (st) st.innerHTML = `<span style="color:#22c55e">${mumuArrText(res)}</span>`;
    }
  }
  toast(`เรียงจอสำเร็จ ${ok}/${list.length} เครื่อง`, ok === list.length ? 'success' : 'info');
}

// ── ปุ่มลัดบนแถบบนสุด — กดได้จากทุกหน้า ไม่ต้องเข้าหน้า MuMu ก่อน ──
// ยิงทีละเครื่อง ห้ามขนานกัน เพราะ mumuReq ดัก event 'request_sent' แบบ once
// ถ้าส่งพร้อมกันหลายตัว response จะสลับกันไปเข้าคำขอผิดตัว
async function quickAllAgents(sub, opts, verb) {
  const list = (typeof agentsData !== 'undefined' && agentsData) ? agentsData.slice() : [];
  if (!list.length) { toast('ยังไม่มีเครื่องลูกออนไลน์', 'info'); return; }
  toast(`กำลัง${verb} ${list.length} เครื่อง...`, 'info');
  let ok = 0;
  const errs = [];
  for (const a of list) {
    const res = await mumuReq(a.agent_id, sub, [], opts);
    if (res.error) errs.push((a.name || a.hostname || a.agent_id) + ': ' + res.error);
    else ok++;
  }
  if (errs.length) {
    console.warn('[' + verb + '] เครื่องที่ไม่สำเร็จ:', errs);
    toast(`${verb}สำเร็จ ${ok}/${list.length} เครื่อง — ไม่สำเร็จ ${errs.length} (ดูรายละเอียดใน Console)`, 'info');
  } else {
    toast(`${verb}สำเร็จครบ ${ok} เครื่อง`, 'success');
  }
}

function quickArrangeAll() {
  return quickAllAgents('arrange', mumuArrOpts(), 'เรียงจอ');
}

function quickMinimizeAll() {
  return quickAllAgents('minimize_all', null, 'พับทุกแอป');
}

function openMumuDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const agents = agentsData || [];
  window._mumuAgents = agents.slice();
  if (!agents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }
  const cards = agents.map((a, i) => {
    const label = escHtml(a.name || a.hostname || a.agent_id);
    return `<div class="mumu-card" id="mm_card_${i}">
      <div class="mumu-head">
        <span class="mumu-name">🖥️ ${label}</span>
        <div class="mumu-actions">
          <button class="btn" onclick="mumuLoad(${i})">🔄 โหลดจอ</button>
          <button class="btn btn-primary" onclick="mumuOpenSel(${i})">▶️ เปิดที่เลือก</button>
          <button class="btn" onclick="mumuArrange(${i})">🔲 เรียงจอ</button>
          <button class="btn" onclick="mumuMinimize(${i})">🗕 พับทุกแอป</button>
          <button class="btn" onclick="mmDisplay(${i})">⚙️ ตั้งค่าจอ</button>
          <button class="btn btn-danger" onclick="mumuClose(${i})">⛔ ปิดทั้งหมด</button>
        </div>
      </div>
      <div class="mumu-body" id="mm_body_${i}"><span style="color:var(--text-dim); font-size:12px">กด "โหลดจอ" เพื่อดึงรายชื่อ instance มาติ๊กเลือก</span></div>
      <div class="mumu-status" id="mm_status_${i}" style="font-size:12px; margin-top:8px"></div>
    </div>`;
  }).join('');
  const dcfg = mmDispCfg();
  content.innerHTML = `
    <div class="pick-panel" style="margin-bottom:14px">
      <div class="pick-head">
        <span class="pick-title">⚙️ ตั้งค่าจอ MuMu — ความละเอียด / FPS / CPU / RAM / root / renderer / App running (ปล่อยว่าง = ไม่แตะค่าเดิม)</span>
      </div>
      <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center; font-size:13px">
        <label style="display:flex; align-items:center; gap:5px">กว้าง
          <input type="number" id="mdW" min="240" max="3840" placeholder="960" value="${escAttr(dcfg.width)}" style="width:78px; padding:6px 8px" onchange="mmDispSave()"></label>
        <label style="display:flex; align-items:center; gap:5px">สูง
          <input type="number" id="mdH" min="240" max="2160" placeholder="540" value="${escAttr(dcfg.height)}" style="width:78px; padding:6px 8px" onchange="mmDispSave()"></label>
        <label style="display:flex; align-items:center; gap:5px">DPI
          <input type="number" id="mdDpi" min="80" max="640" placeholder="160" value="${escAttr(dcfg.dpi)}" style="width:70px; padding:6px 8px" onchange="mmDispSave()"></label>
        <label style="display:flex; align-items:center; gap:5px; color:var(--accent); font-weight:600">FPS
          <input type="number" id="mdFps" min="15" max="240" placeholder="60" value="${escAttr(dcfg.fps)}" style="width:70px; padding:6px 8px" onchange="mmDispSave()"></label>
        <label style="display:flex; align-items:center; gap:5px">CPU core
          <input type="number" id="mdCpu" min="1" max="16" placeholder="2" value="${escAttr(dcfg.cpu)}" style="width:64px; padding:6px 8px" onchange="mmDispSave()"></label>
        <label style="display:flex; align-items:center; gap:5px">RAM GB
          <input type="number" id="mdRam" min="1" max="32" placeholder="2" value="${escAttr(dcfg.ram)}" style="width:64px; padding:6px 8px" onchange="mmDispSave()"></label>
        <label style="display:flex; align-items:center; gap:5px" title="สิทธิ์ root ในจอ (ปล่อย 'ไม่แตะ' = คงค่าเดิม)">root
          <select id="mdRoot" style="padding:6px 8px; font-size:13px" onchange="mmDispSave()">
            <option value=""${dcfg.root === '' ? ' selected' : ''}>— ไม่แตะ —</option>
            <option value="1"${dcfg.root === '1' ? ' selected' : ''}>เปิด</option>
            <option value="0"${dcfg.root === '0' ? ' selected' : ''}>ปิด</option>
          </select></label>
        <label style="display:flex; align-items:center; gap:5px" title="โหมดกราฟิกของจอ (Vulkan / DirectX) — ปล่อย 'ไม่แตะ' = คงค่าเดิม">renderer
          <select id="mdRenderer" style="padding:6px 8px; font-size:13px" onchange="mmDispSave()">
            <option value=""${dcfg.renderer === '' ? ' selected' : ''}>— ไม่แตะ —</option>
            <option value="vk"${dcfg.renderer === 'vk' ? ' selected' : ''}>Vulkan</option>
            <option value="dx"${dcfg.renderer === 'dx' ? ' selected' : ''}>DirectX</option>
          </select></label>
        <label style="display:flex; align-items:center; gap:5px" title="App running (ตั้งค่า > Others): ให้แอปหลายตัวรันค้างเบื้องหลังตอนจอว่าง — ปล่อย 'ไม่แตะ' = คงค่าเดิม">App running
          <select id="mdKeep" style="padding:6px 8px; font-size:13px" onchange="mmDispSave()">
            <option value=""${dcfg.keepalive === '' ? ' selected' : ''}>— ไม่แตะ —</option>
            <option value="1"${dcfg.keepalive === '1' ? ' selected' : ''}>เปิด</option>
            <option value="0"${dcfg.keepalive === '0' ? ' selected' : ''}>ปิด</option>
          </select></label>
        <label style="display:flex; align-items:center; gap:6px; cursor:pointer">
          <input type="checkbox" id="mdRestart" ${dcfg.restart ? 'checked' : ''} style="width:auto; margin:0" onchange="mmDispSave()"> รีจอที่เปิดอยู่ให้เอง</label>
        <button class="btn btn-primary" onclick="mmDisplayAll()">⚙️ ใช้กับทุกเครื่อง</button>
      </div>
      <div style="font-size:12px; color:var(--text-dim); margin-top:8px">
        ค่าที่ปล่อยว่างจะไม่ถูกแตะ · ความละเอียดต้องใส่ครบทั้ง กว้าง+สูง+DPI ถึงจะมีผล · จอที่ปิดอยู่ค่าจะมีผลตอนเปิดครั้งถัดไป
      </div>
    </div>
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🎮 MuMu Player 12 — เปิด/ปิด รายเครื่อง</h2>
      <button class="btn" onclick="mumuLoadAll()">🔄 โหลดจอทุกเครื่อง</button>
      <span style="display:inline-flex; align-items:center; gap:6px; font-size:12px; color:var(--text-dim)">
        เรียงแบบ
        <select id="mmArrMode" onchange="mumuArrModeChanged()" title="Arrange ของ MuMu = ปุ่ม Arrange ในหน้าต่าง MuMuPlayer (MuMuManager sort) · ตารางเอง = ใช้ ขนาดจอ/คอลัมน์/ห่าง ด้านขวา"
                style="padding:6px 8px; font-size:12px">
          <option value="mumu" selected>Arrange ของ MuMu</option>
          <option value="grid">ตารางเอง (ขนาด/คอลัมน์/ห่าง)</option>
        </select>
        ขนาดจอ
        <select id="mmSize" onchange="mumuSizeChanged()" title="ความกว้างต่อจอ"
                style="padding:6px 8px; font-size:12px">
          <option value="160">จิ๋ว 160px</option>
          <option value="200">เล็กมาก 200px</option>
          <option value="260" selected>เล็ก 260px</option>
          <option value="340">กลาง 340px</option>
          <option value="460">ใหญ่ 460px</option>
          <option value="0">ยืดเต็มจอ</option>
        </select>
        คอลัมน์
        <input id="mmCols" type="number" min="1" max="12" placeholder="auto" title="ปล่อยว่าง = คำนวณให้เอง"
               style="width:64px; padding:6px 8px; font-size:12px">
        ห่าง
        <input id="mmGap" type="number" min="0" max="60" value="0" title="ระยะห่างระหว่างจอ (px)"
               style="width:60px; padding:6px 8px; font-size:12px">
      </span>
      <button class="btn btn-primary" onclick="mumuOpenAllMachines()" title="สั่งเปิด MuMu ทุกจอ ของทุกเครื่องพร้อมกัน (กดทีเดียว)">▶️ เปิด MuMu ทุกจอ ทุกเครื่อง</button>
      <button class="btn btn-primary" onclick="mumuArrangeAll()">🔲 เรียงจอทุกเครื่อง</button>
      <button class="btn" onclick="mumuMinimizeAll()">🗕 พับทุกแอป ทุกเครื่อง</button>
      <button class="btn btn-danger" onclick="mumuCloseAll()">⛔ ปิด MuMu ทุกเครื่อง</button>
    </div>
    <div id="mmProg" class="mm-prog" style="display:none">
      <div class="mm-prog-top"><span id="mmProgMsg"></span><span id="mmProgPct" style="color:var(--text-dim)"></span></div>
      <div class="mm-prog-track"><div id="mmProgBar" class="mm-prog-bar"></div></div>
    </div>
    <div class="mumu-grid">${cards}</div>`;
  // คืนค่าขนาดจอที่เคยเลือกไว้ ให้ตรงกับที่ปุ่มลัดบนแถบบนสุดใช้อยู่
  const sizeSel = document.getElementById('mmSize');
  const savedSize = localStorage.getItem(MM_SIZE_KEY);
  if (sizeSel && savedSize !== null && [...sizeSel.options].some(o => o.value === savedSize)) {
    sizeSel.value = savedSize;
  }
  // คืนวิธีเรียงจอที่เคยเลือกไว้ (Arrange ของ MuMu / ตารางเอง) + หรี่ช่องที่ไม่ได้ใช้
  const arrSel = document.getElementById('mmArrMode');
  if (arrSel) { arrSel.value = mumuArrMode(); mumuArrModeChanged(); }
}

async function mumuLoad(i) {
  const a = (window._mumuAgents || [])[i];
  if (!a) return;
  const body = document.getElementById('mm_body_' + i);
  document.getElementById('mm_status_' + i).innerHTML = '';
  body.innerHTML = '<span style="color:var(--accent); font-size:12px">⏳ กำลังโหลดรายชื่อจอ...</span>';
  // เครื่องหลายจอ + รันบอทอยู่ MuMuManager ตอบช้า รอได้นานขึ้น (ให้มากกว่าฝั่ง agent)
  const res = await mumuReq(a.agent_id, 'list', [], {}, 150000);
  if (res.error) { body.innerHTML = `<span style="color:var(--danger); font-size:12px">❌ ${escHtml(res.error)}</span>`; return; }
  const insts = res.instances || [];
  if (!insts.length) { body.innerHTML = '<span style="color:var(--warning); font-size:12px">ไม่พบ instance</span>'; return; }
  const running = insts.filter(x => x.running).length;
  // หัวลิสต์: จำนวนจอ + เปิดกี่จอ + ปุ่มเลือกทุกจอ (ติ๊กทีเดียวทั้งการ์ด)
  const head = `<div class="mumu-inst-head">
      <span>🖥️ <b>${insts.length}</b> จอ · <span style="color:var(--success)">🟢 ${running} เปิด</span></span>
      <label class="mumu-selall" title="ติ๊ก/ยกเลิกทุกจอในเครื่องนี้">
        <input type="checkbox" onchange="mmToggleAll(${i}, this.checked)"> เลือกทุกจอ
      </label>
    </div>`;
  // ชิปกระชับ: โชว์ #เลขจอ เด่นๆ (ชื่อเต็มอยู่ใน tooltip) ลงได้หลายอันต่อแถว การ์ดจะได้ไม่ยาว
  const chips = insts.map(ins => `<label class="mumu-inst"
      title="${escAttr(String(ins.name))}  ·  จอ #${escAttr(String(ins.index))}  ·  ${ins.running ? 'กำลังเปิดอยู่' : 'ปิดอยู่'}">
      <input type="checkbox" class="mm_chk_${i}" value="${escAttr(String(ins.index))}">
      <span>${ins.running ? '🟢' : '⚪'} #${escHtml(String(ins.index))}</span>
    </label>`).join('');
  body.innerHTML = head + `<div class="mumu-inst-wrap">${chips}</div>`;
}

// ติ๊ก/ยกเลิกทุกจอในการ์ดเครื่องเดียว (ใช้กับปุ่ม "เปิดที่เลือก" / "ตั้งค่าจอ")
function mmToggleAll(i, checked) {
  document.querySelectorAll('.mm_chk_' + i).forEach(cb => { cb.checked = checked; });
}

async function mumuLoadAll() {
  const agents = window._mumuAgents || [];
  const n = agents.length;
  if (!n) return;
  mmProgress(`🔄 กำลังโหลดจอ... 0/<b>${n}</b> เครื่อง`, 0);
  for (let i = 0; i < n; i++) {           // ทำทีละเครื่อง กัน request ชนกัน
    const nm = agents[i].name || agents[i].hostname || agents[i].agent_id;
    mmProgress(`🔄 กำลังโหลดจอ <b>${escHtml(nm)}</b> ... (เสร็จ ${i}/<b>${n}</b> เครื่อง)`,
               Math.round(i * 100 / n));
    await mumuLoad(i);
  }
  mmProgress(`✅ โหลดจอครบ <b>${n}</b> เครื่อง`, 100, 'var(--success)');
  setTimeout(mmProgressHide, 6000);
}

async function mumuOpenSel(i) {
  const a = (window._mumuAgents || [])[i];
  if (!a) return;
  const checked = [...document.querySelectorAll('.mm_chk_' + i + ':checked')].map(c => c.value);
  if (!checked.length) { toast('ยังไม่ได้ติ๊กจอที่จะเปิด (กด "โหลดจอ" ก่อนถ้ายังไม่มีรายการ)', 'info'); return; }
  const status = document.getElementById('mm_status_' + i);
  status.innerHTML = `<span style="color:var(--accent)">⏳ กำลังเปิดจอ ${escHtml(checked.join(', '))}...</span>`;
  const res = await mumuReq(a.agent_id, 'open', checked);
  if (res.error) { status.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`; return; }
  status.innerHTML = `<span style="color:#22c55e">✅ สั่งเปิดจอ ${escHtml((res.opened || []).join(', '))} แล้ว</span>`;
  setTimeout(() => mumuLoad(i), 3500);   // รีเฟรชสถานะจอหลังเปิด
}

async function mumuClose(i) {
  const a = (window._mumuAgents || [])[i];
  if (!a) return;
  const name = a.name || a.hostname || a.agent_id;
  if (!confirm(`⛔ ปิด MuMu ทั้งหมดที่เครื่อง "${name}" ?\n(taskkill ทุก process ของ MuMu)`)) return;
  const status = document.getElementById('mm_status_' + i);
  status.innerHTML = '<span style="color:var(--accent)">⏳ กำลังปิด...</span>';
  const res = await mumuReq(a.agent_id, 'close', []);
  if (res.error) { status.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`; return; }
  status.innerHTML = `<span style="color:#22c55e">✅ ปิดแล้ว ${res.count || 0} process</span>`;
  setTimeout(() => mumuLoad(i), 1500);
}

async function mumuCloseAll() {
  const agents = window._mumuAgents || [];
  if (!agents.length) return;
  if (!confirm(`⛔ ปิด MuMu ทั้งหมดของทุกเครื่อง (${agents.length} เครื่อง) ?`)) return;
  for (let i = 0; i < agents.length; i++) {
    const status = document.getElementById('mm_status_' + i);
    if (status) status.innerHTML = '<span style="color:var(--accent)">⏳ กำลังปิด...</span>';
    const res = await mumuReq(agents[i].agent_id, 'close', []);
    if (status) status.innerHTML = res.error
      ? `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`
      : `<span style="color:#22c55e">✅ ปิดแล้ว ${res.count || 0} process</span>`;
  }
  toast('สั่งปิด MuMu ทุกเครื่องแล้ว', 'success');
}

// ── แถบความคืบหน้าของหน้า MuMu (เปิดทุกจอ ฯลฯ) ──
function mmProgress(msg, pct, color) {
  const box = document.getElementById('mmProg');
  if (!box) return;
  box.style.display = '';
  const m = document.getElementById('mmProgMsg'); if (m) m.innerHTML = msg;
  const p = document.getElementById('mmProgPct'); if (p) p.textContent = pct >= 0 ? pct + '%' : '';
  const bar = document.getElementById('mmProgBar');
  if (bar) {
    bar.style.width = Math.max(0, Math.min(100, pct < 0 ? 0 : pct)) + '%';
    bar.style.background = color || 'var(--accent)';
  }
}
function mmProgressHide() { const b = document.getElementById('mmProg'); if (b) b.style.display = 'none'; }

// ▶️ เปิด MuMu "ทุกจอ" ของทุกเครื่องพร้อมกัน (กดทีเดียว) — ใช้ open_all ที่ agent มีอยู่แล้ว
// เปิดหลายจอต่อเครื่อง booting ช้า จึงรอได้นาน (240 วิ/เครื่อง) แล้วค่อยรีเฟรชสถานะจอทีเดียว
// มีแถบ progress บอกว่าเปิดไปกี่เครื่อง/รวมกี่จอแล้ว
async function mumuOpenAllMachines() {
  const agents = window._mumuAgents || [];
  if (!agents.length) { toast('ยังไม่มีเครื่องลูกออนไลน์', 'info'); return; }
  if (!confirm(`▶️ เปิด MuMu "ทุกจอ" ของทุกเครื่อง (${agents.length} เครื่อง) ?\nจอเยอะอาจใช้เวลาสักครู่`)) return;
  let ok = 0, total = 0, failed = 0;
  mmProgress(`▶️ กำลังเปิด MuMu ทุกจอ... 0/<b>${agents.length}</b> เครื่อง`, 0);
  for (let i = 0; i < agents.length; i++) {
    const a = agents[i];
    const nm = a.name || a.hostname || a.agent_id;
    const status = document.getElementById('mm_status_' + i);
    if (status) status.innerHTML = '<span style="color:var(--accent)">⏳ กำลังเปิดทุกจอ...</span>';
    mmProgress(`▶️ กำลังเปิด <b>${escHtml(nm)}</b> ... (เสร็จ ${i}/<b>${agents.length}</b> เครื่อง · รวม <b>${total}</b> จอ)`,
               Math.round(i * 100 / agents.length));
    const res = await mumuReq(a.agent_id, 'open_all', [], {}, 240000);
    if (res.error) {
      failed++;
      if (status) status.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`;
    } else {
      ok++; total += (res.count || 0);
      if (status) status.innerHTML = `<span style="color:#22c55e">✅ สั่งเปิด ${res.count || 0} จอแล้ว</span>`;
    }
    const doneN = i + 1, last = doneN === agents.length;
    mmProgress(
      `▶️ เปิดแล้ว <b>${doneN}</b>/<b>${agents.length}</b> เครื่อง · รวม <b>${total}</b> จอ`
        + (failed ? ` · <span style="color:var(--danger)">พลาด ${failed}</span>` : ''),
      Math.round(doneN * 100 / agents.length),
      last ? (failed ? 'var(--warning)' : 'var(--success)') : 'var(--accent)');
  }
  // รีเฟรชสถานะจอทั้งหมดทีเดียว (ทำทีละเครื่องกัน request ชนกัน) หลังจอเริ่ม boot
  setTimeout(() => { if (document.getElementById('mm_body_0')) mumuLoadAll(); }, 5000);
  toast(`สั่งเปิด MuMu ทุกจอ: ${ok}/${agents.length} เครื่อง (รวม ${total} จอ)`,
        ok === agents.length ? 'success' : 'info');
  setTimeout(mmProgressHide, 9000);   // ซ่อนแถบหลังจบสักครู่
}

// ═══════════════════════════════════════════════════════════
//  ONE-CLICK COMBO — หยุดบอท → ปิด MuMu → เปิด MuMu ทุกจอ → รอจอบูต → รันไฟล์ .bat
//  ทุกเครื่องที่ติ๊กทำ "พร้อมกัน" (แต่ละเครื่องมีลำดับของตัวเอง) — ใช้แทนการกดทีละปุ่ม
// ═══════════════════════════════════════════════════════════
let _ocAgents = [];
let _ocRunning = false;
const OC_KEY = 'ocCfg';
const OC_S = (c, t) => '<span style="color:var(--' + c + '); font-size:12px">' + t + '</span>';

function ocCfg() {
  let c = { base: 'pes', name: 'login.bat', hidden: false, stop: true, close: true, open: true, arrange: true, wait: 90, screens: '' };
  try { c = Object.assign(c, JSON.parse(localStorage.getItem(OC_KEY) || '{}')); } catch (e) {}
  const g = (id) => document.getElementById(id);
  if (g('ocProject')) c.base = g('ocProject').value;
  if (g('ocFile')) c.name = (g('ocFile').value || '').trim();
  if (g('ocHidden')) c.hidden = g('ocHidden').checked;
  if (g('ocStop')) c.stop = g('ocStop').checked;
  if (g('ocClose')) c.close = g('ocClose').checked;
  if (g('ocOpen')) c.open = g('ocOpen').checked;
  if (g('ocArrange')) c.arrange = g('ocArrange').checked;
  if (g('ocWait')) { const w = parseInt(g('ocWait').value, 10); c.wait = isNaN(w) ? 90 : Math.max(0, Math.min(900, w)); }
  if (g('ocScreens')) c.screens = (g('ocScreens').value || '').trim();
  return c;
}

// ── "จอที่จะเปิด": ว่าง = ทุกจอ · ตัวเลขเดียว = กี่จอแรก · ช่วง/รายการ = เจาะจงเลขจอ ──
//    เช่น ''        -> ทุกจอ
//         '8'       -> 8 จอแรก (เอาจากรายชื่อจอจริงของเครื่องนั้น จอที่ถูกลบไปแล้วไม่นับ)
//         '0-7'     -> จอเลข 0 ถึง 7
//         '0,2,5'   -> เฉพาะจอ 0, 2, 5
function ocParseScreens(txt) {
  const t = String(txt || '').trim();
  if (!t) return { mode: 'all' };
  if (/^\d+$/.test(t)) {
    const n = parseInt(t, 10);
    return n > 0 ? { mode: 'count', n: n } : { mode: 'all' };
  }
  const idx = [];
  for (const part of t.split(',')) {
    const p = part.trim();
    if (!p) continue;
    const m = p.match(/^(\d+)\s*-\s*(\d+)$/);
    if (m) {
      let a = parseInt(m[1], 10), b = parseInt(m[2], 10);
      if (a > b) { const tmp = a; a = b; b = tmp; }
      for (let k = a; k <= b && idx.length < 500; k++) idx.push(k);
    } else if (/^\d+$/.test(p)) {
      idx.push(parseInt(p, 10));
    } else {
      return { mode: 'bad', bad: p };
    }
  }
  const uniq = [...new Set(idx)].sort((x, y) => x - y);
  return uniq.length ? { mode: 'list', idx: uniq } : { mode: 'all' };
}

function ocScreensText(txt) {
  const r = ocParseScreens(txt);
  if (r.mode === 'bad') return { ok: false, html: '<span style="color:var(--danger)">อ่านไม่ออก: ' + escHtml(r.bad) + '</span>' };
  if (r.mode === 'all') return { ok: true, html: '<span style="color:var(--text-dim)">เปิด <b>ทุกจอ</b>ที่มีในเครื่องนั้น · ใส่ตัวเลข เช่น <b>8</b> = 8 จอแรก · <b>0-7</b> หรือ <b>0,2,5</b> = เจาะจงเลขจอ (จอเดียวใช้ <b>0-0</b>)</span>' };
  if (r.mode === 'count') return { ok: true, html: '<span style="color:var(--success)">เปิด <b>' + r.n + ' จอแรก</b> ของแต่ละเครื่อง</span>' };
  const show = r.idx.slice(0, 20).join(', ') + (r.idx.length > 20 ? ' ...' : '');
  return { ok: true, html: '<span style="color:var(--success)">เปิด <b>' + r.idx.length + ' จอ</b> (เลข ' + show + ')</span>' };
}

// ป้ายสั้นสำหรับกล่องยืนยัน (ocScreensText เป็นตัวเต็มมีคำอธิบายยาว ใช้โชว์ใต้ช่องกรอก)
function ocScreensShort(txt) {
  const r = ocParseScreens(txt);
  if (r.mode === 'count') return r.n + ' จอแรก';
  if (r.mode === 'list') return r.idx.length + ' จอ (' + r.idx.slice(0, 8).join(',') + (r.idx.length > 8 ? '...' : '') + ')';
  return 'ทุกจอ';
}

function ocScreensHint() {
  const el = document.getElementById('ocScreensHint');
  if (el) el.innerHTML = ocScreensText((document.getElementById('ocScreens') || {}).value).html;
  ocSaveCfg();
}
function ocSaveCfg() { try { localStorage.setItem(OC_KEY, JSON.stringify(ocCfg())); } catch (e) {} }
function ocIncluded() {
  return _ocAgents.map((a, i) => i).filter(i => { const e = document.getElementById('oc_inc_' + i); return e && e.checked; });
}
function ocTickAll(v) { _ocAgents.forEach((a, i) => { const e = document.getElementById('oc_inc_' + i); if (e) e.checked = v; }); }
function ocOnProjectChange() { ocSaveCfg(); ocLoadFiles(); }

function openOneClickDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  _ocAgents = (agentsData || []).slice();
  if (!_ocAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }
  const cfg = ocCfg();   // ยังไม่มี element บนหน้า → ได้ค่าที่จำไว้ล่าสุด
  const inputStyle = 'background:var(--bg-card); border:1px solid var(--border); color:var(--text-primary); border-radius:8px; padding:8px 10px';
  const projOpts = RUN_PROJECTS.map(p =>
    `<option value="${escAttr(p.key)}" ${cfg.base === p.key ? 'selected' : ''}>${escHtml(p.label)}</option>`).join('');
  const cards = _ocAgents.map((a, i) => {
    const label = escHtml(a.name || a.hostname || a.agent_id);
    return `<div class="mumu-card" id="oc_card_${i}">
      <div class="mumu-head">
        <label style="display:flex; align-items:center; gap:8px; cursor:pointer; font-weight:700; font-size:14px">
          <input type="checkbox" class="oc_inc" id="oc_inc_${i}" checked style="width:auto; margin:0">
          <span>🖥️ ${label}</span>
        </label>
        <div class="mumu-actions">
          <button class="btn" onclick="ocRunOne(${i})" title="ทำ one-click เฉพาะเครื่องนี้">🚀 เครื่องนี้</button>
        </div>
      </div>
      <div class="mumu-body" id="oc_status_${i}"><span style="color:var(--text-dim); font-size:12px">⚪ พร้อม</span></div>
    </div>`;
  }).join('');
  const chk = (id, on, text, title) =>
    `<label style="display:flex; align-items:center; gap:6px; font-size:13px; cursor:pointer; white-space:nowrap" title="${escAttr(title || '')}">
       <input type="checkbox" id="${id}" ${on ? 'checked' : ''} style="width:auto; margin:0" onchange="ocSaveCfg()"> ${text}</label>`;

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🚀 One-click combo — ปิด/เปิด MuMu ใหม่ทั้งหมด แล้วรันบอทเอง</h2>
      <button class="btn btn-primary" onclick="openOneClickDashboard()">🔄 รีเฟรช</button>
    </div>
    <div class="pick-panel" style="margin-bottom:14px">
      <div class="pick-head">
        <span class="pick-title">⚙️ ขั้นตอนที่จะทำ (ติ๊ก = ทำ) — ทุกเครื่องที่เลือกทำพร้อมกัน แต่ละเครื่องไล่ตามลำดับ</span>
      </div>
      <div style="display:flex; gap:12px; flex-wrap:wrap; align-items:center; margin-bottom:10px">
        ${chk('ocStop', cfg.stop, '1️⃣ หยุดบอทเดิมในโฟลเดอร์โปรเจกต์', 'ฆ่า process .bat/.py ที่รันอยู่ในโฟลเดอร์โปรเจกต์ก่อน')}
        ${chk('ocClose', cfg.close, '2️⃣ ปิด MuMu ทั้งหมด', 'taskkill ทุก process MuMu ของเครื่องนั้น')}
        ${chk('ocOpen', cfg.open, '3️⃣ เปิด MuMu', 'สั่งเปิดจอตามช่อง "จอที่จะเปิด" ข้างๆ')}
        <label style="display:flex; align-items:center; gap:6px; font-size:13px; white-space:nowrap"
               title="ว่าง = ทุกจอ · ตัวเลขเดียว เช่น 8 = เปิด 8 จอแรก · ช่วง/รายการ เช่น 0-7 หรือ 0,2,5 = เปิดเฉพาะจอนั้น · อยากได้จอเดียวใช้ 0-0">
          🖥️ จอที่จะเปิด <input type="text" id="ocScreens" value="${escAttr(cfg.screens || '')}"
            placeholder="ว่าง = ทุกจอ" style="width:120px; padding:6px 8px" oninput="ocScreensHint()"></label>
        <label style="display:flex; align-items:center; gap:6px; font-size:13px; white-space:nowrap" title="หลังสั่งเปิดจอ รอให้จอบูตเสร็จก่อนค่อยเรียงจอ/รัน .bat">
          ⏳ รอจอบูต <input type="number" id="ocWait" min="0" max="900" value="${cfg.wait}" style="width:70px; padding:6px 8px" onchange="ocSaveCfg()"> วิ</label>
        ${chk('ocArrange', cfg.arrange, '4️⃣ เรียงจอ', 'เรียงหน้าต่าง MuMu ด้วยปุ่ม Arrange ของ MuMu (หรือแบบตารางตามที่ตั้งไว้ในหน้า MuMu) หลังจอบูตเสร็จ')}
      </div>
      <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center">
        <span style="font-size:13px; white-space:nowrap">5️⃣ รันไฟล์</span>
        <select id="ocProject" class="btn project-select" style="${inputStyle}" onchange="ocOnProjectChange()">${projOpts}</select>
        <input type="text" id="ocFile" list="ocFileList" class="dash-search" style="flex:1; min-width:200px"
               placeholder="login.bat หรือ app.exe" value="${escAttr(cfg.name)}" oninput="ocSaveCfg(); ocHighlightChips()">
        <datalist id="ocFileList"></datalist>
        ${chk('ocHidden', cfg.hidden, 'ซ่อนหน้าต่าง', 'รัน .bat / .exe แบบไม่โชว์หน้าต่าง cmd ที่เครื่องลูก')}
      </div>
      <div id="ocScreensHint" style="font-size:11px; margin-top:8px">${ocScreensText(cfg.screens).html}</div>
      <div id="ocFileHint" style="font-size:11px; color:var(--text-dim); margin-top:4px">⏳ กำลังดึงรายชื่อไฟล์...</div>
      <div id="ocFileChips" style="display:flex; gap:6px; flex-wrap:wrap; margin-top:8px; max-height:96px; overflow-y:auto"></div>
      <div class="pick-head" style="margin:12px 0 0">
        <button class="btn btn-primary" id="ocGoBtn" onclick="ocRunAll()">🚀 เริ่ม One-click (เครื่องที่ติ๊ก)</button>
        <button class="btn" id="ocUpdBtn" onclick="ocUpdateAgents()"
                title="ดึง agent.py ตัวล่าสุดมาแล้วรีสตาร์ท agent — ต้องทำก่อนถ้าเครื่องขึ้น Unknown action">
          ⬆️ อัปเดต agent (ที่ติ๊ก)</button>
        <label style="display:flex; align-items:center; gap:6px; font-size:13px; white-space:nowrap"
               title="หน่วงเวลาก่อนเครื่องรีสตาร์ทจริง — ยกเลิกได้ภายในเวลานี้">
          ♻️ หน่วง <input type="number" id="ocRebootDelay" min="5" max="600" value="30"
            style="width:70px; padding:6px 8px"> วิ</label>
        <button class="btn" id="ocRebootBtn" style="border-color:var(--danger); color:var(--danger)"
                onclick="ocRebootAll()" title="สั่งรีสตาร์ท Windows ของเครื่องที่ติ๊ก (ของจริง ไม่ใช่แค่ปิด agent)">
          ♻️ รีสตาร์ทเครื่อง (ที่ติ๊ก)</button>
        <button class="btn" id="ocRebootCancelBtn" onclick="ocRebootAll(true)"
                title="ยกเลิกคำสั่งรีสตาร์ทที่ตั้งค้างไว้ ใช้ได้ก่อนครบเวลาหน่วง">
          ✋ ยกเลิกรีสตาร์ท</button>
        <span style="flex:1"></span>
        <button class="btn" onclick="ocTickAll(true)">ติ๊กทุกเครื่อง</button>
        <button class="btn" onclick="ocTickAll(false)">เอาออกทั้งหมด</button>
      </div>
    </div>
    <div id="mmProg" class="mm-prog" style="display:none">
      <div class="mm-prog-top"><span id="mmProgMsg"></span><span id="mmProgPct" style="color:var(--text-dim)"></span></div>
      <div class="mm-prog-track"><div id="mmProgBar" class="mm-prog-bar"></div></div>
    </div>
    <div class="mumu-grid">${cards}</div>`;
  ocLoadFiles();
}

let _runListGen = 0;

function _renderRunnableChips(opts, allFiles, basePath, okCount, totalCount) {
  const sorted = [...allFiles].sort((x, y) => {
    const rx = /\.exe$/i.test(x) ? 0 : /\.(bat|cmd)$/i.test(x) ? 1 : 2;
    const ry = /\.exe$/i.test(y) ? 0 : /\.(bat|cmd)$/i.test(y) ? 1 : 2;
    return (rx - ry) || x.localeCompare(y);
  });
  const chipFiles = sorted.filter(f => /\.(bat|cmd|exe)$/i.test(f));
  const dlFiles = opts.includePyInList ? sorted : chipFiles;
  const exeCount = chipFiles.filter(f => /\.exe$/i.test(f)).length;
  const batCount = chipFiles.length - exeCount;

  const dl = document.getElementById(opts.listId);
  if (dl) dl.innerHTML = dlFiles.map(f => `<option value="${escAttr(f)}">`).join('');

  const chips = document.getElementById(opts.chipsId);
  if (chips) {
    chips.innerHTML = chipFiles.map(f => {
      const isExe = /\.exe$/i.test(f);
      const icon = isExe ? '⚙️' : '📄';
      const style = isExe ? 'padding:4px 10px; font-size:12px; border-color:var(--accent)' : 'padding:4px 10px; font-size:12px';
      return `<button type="button" class="btn run-file-chip" data-file="${escAttr(f)}" style="${style}" onclick="${opts.pickFn}('${escAttr(f)}')">${icon} ${escHtml(f)}</button>`;
    }).join('');
    if (opts.highlightFn) opts.highlightFn();
  }

  const hint = document.getElementById(opts.hintId);
  if (hint) {
    if (chipFiles.length) {
      hint.innerHTML = `พบไฟล์ที่รันได้ ${chipFiles.length} ไฟล์ (.exe ${exeCount} · .bat/.cmd ${batCount}) ในโฟลเดอร์ <code>${escHtml(basePath || opts.base)}</code> (รวมจาก ${okCount}/${totalCount} เครื่อง) — กดปุ่มด้านล่างหรือช่องกรอกเพื่อเลือก`;
    } else if (okCount > 0) {
      hint.innerHTML = `<span style="color:var(--warning)">ไม่มีไฟล์ .bat / .exe ในโฟลเดอร์ <code>${escHtml(basePath || opts.base)}</code> (ตรวจแล้ว ${okCount}/${totalCount} เครื่อง) — พิมพ์ชื่อไฟล์เองได้</span>`;
    }
  }
}

async function _loadRunnableFiles(opts) {
  const gen = ++_runListGen;
  const agents = opts.agents || [];
  const hint = document.getElementById(opts.hintId);
  const chips = document.getElementById(opts.chipsId);
  if (chips) chips.innerHTML = '';
  if (hint) hint.innerHTML = '⏳ กำลังดึงรายชื่อไฟล์ .exe / .bat จากเครื่องลูก...';

  const seen = new Set();
  let basePath = '';
  let okCount = 0;

  await Promise.allSettled(agents.map(async (a) => {
    const res = await mcReq(a.agent_id, 'request_run_file', { sub: 'list', base_match: opts.base }, 10000);
    if (gen !== _runListGen) return;
    if (!res || res.error || !Array.isArray(res.files)) return;
    okCount++;
    if (!basePath && res.base) basePath = res.base;
    let changed = (okCount === 1);
    for (const f of res.files) {
      if (!seen.has(f)) { seen.add(f); changed = true; }
    }
    if (changed || okCount === agents.length) {
      _renderRunnableChips(opts, seen, basePath, okCount, agents.length);
    }
  }));

  if (gen !== _runListGen) return;
  if (okCount === 0) {
    if (hint) hint.innerHTML = '<span style="color:var(--warning)">ยังดึงรายชื่อไฟล์จากเครื่องลูกไม่ได้ — พิมพ์ชื่อไฟล์เองได้เลย เช่น login.bat หรือ app.exe</span>';
  } else {
    _renderRunnableChips(opts, seen, basePath, okCount, agents.length);
  }
}

function ocPickFile(name) {
  const el = document.getElementById('ocFile');
  if (el) el.value = name;
  ocSaveCfg();
  ocHighlightChips();
}

function ocHighlightChips() {
  const cur = ((document.getElementById('ocFile') || {}).value || '').trim().toLowerCase();
  document.querySelectorAll('#ocFileChips .run-file-chip').forEach(b => {
    const on = (b.dataset.file || '').toLowerCase() === cur;
    b.classList.toggle('btn-primary', on);
  });
}

async function ocLoadFiles() {
  const cfg = ocCfg();
  return _loadRunnableFiles({
    agents: _ocAgents, base: cfg.base,
    listId: 'ocFileList', chipsId: 'ocFileChips', hintId: 'ocFileHint',
    pickFn: 'ocPickFile', highlightFn: ocHighlightChips, includePyInList: true,
  });
}

// ทำ one-click ให้เครื่องเดียว คืน true = ครบทุกขั้น
async function ocRunOne(i, cfg, quiet) {
  const a = _ocAgents[i];
  if (!a) return false;
  cfg = cfg || ocCfg();
  if (!cfg.name) { toast('ยังไม่ได้ใส่ชื่อไฟล์ .bat ที่จะรัน', 'error'); return false; }
  const el = document.getElementById('oc_status_' + i);
  const set = (h) => { if (el) el.innerHTML = h; };
  const nm = a.name || a.hostname || a.agent_id;
  const steps = [];
  const trail = () => steps.length ? ' <span style="color:var(--text-dim); font-size:11px">(' + escHtml(steps.join(' → ')) + ')</span>' : '';
  const fail = (t) => {
    // agent เก่าไม่รู้จักคำสั่งใหม่ — บอกทางแก้ไปเลย ไม่ใช่โยน error ดิบๆ ให้งง
    if (/unknown action/i.test(String(t))) t += ' — เครื่องนี้ยังใช้ agent เวอร์ชันเก่า กดปุ่ม "⬆️ อัปเดต agent (ที่ติ๊ก)" ก่อน';
    set(OC_S('danger', '❌ ' + escHtml(t)) + trail());
    if (!quiet) toast(nm + ': ' + t, 'error');
    return false;
  };

  if (cfg.stop) {
    set(OC_S('accent', '⏹️ หยุดบอทใน ' + escHtml(cfg.base) + '...'));
    const st = await mcReq(a.agent_id, 'request_run_file', { sub: 'stop', base_match: cfg.base }, 120000);
    if (st.error) return fail('หยุดบอทไม่ได้: ' + st.error);
    steps.push('หยุดบอท ' + (st.count || 0));
  }
  if (cfg.close) {
    set(OC_S('accent', '⛔ ปิด MuMu ทั้งหมด...') + trail());
    const cl = await mcReq(a.agent_id, 'request_mumu', { sub: 'close', indices: [] }, 300000);
    if (cl.error) return fail('ปิด MuMu ไม่ได้: ' + cl.error);
    steps.push('ปิด MuMu ' + (cl.count || 0) + ' process');
    await _sleep(5000);           // ให้ process MuMu ตายสนิทก่อนสั่งเปิดใหม่
  }
  if (cfg.open) {
    const want = ocParseScreens(cfg.screens);
    let op;
    if (want.mode === 'all' || want.mode === 'bad') {
      set(OC_S('accent', '▶️ เปิด MuMu ทุกจอ...') + trail());
      op = await mcReq(a.agent_id, 'request_mumu', { sub: 'open_all', indices: [] }, 240000);
    } else {
      let idx = want.idx;
      if (want.mode === 'count') {
        // "กี่จอแรก" = เอาจากรายชื่อจอจริงของเครื่องนั้น (เลขจออาจไม่เรียง/มีช่องว่างถ้าเคยลบจอ)
        set(OC_S('accent', '🔎 ดูรายชื่อจอ...') + trail());
        const ls = await mcReq(a.agent_id, 'request_mumu', { sub: 'list', indices: [] }, 60000);
        if (ls.error) return fail('ดูรายชื่อจอไม่ได้: ' + ls.error);
        const all = (ls.instances || []).map(x => x.index);
        idx = all.slice(0, want.n);
        if (!idx.length) return fail('เครื่องนี้ไม่มีจอให้เปิด');
        if (idx.length < want.n) steps.push('มีแค่ ' + idx.length + ' จอ (ขอ ' + want.n + ')');
      }
      set(OC_S('accent', '▶️ เปิด MuMu ' + idx.length + ' จอ (' + idx.slice(0, 10).join(',') + (idx.length > 10 ? '...' : '') + ')...') + trail());
      op = await mcReq(a.agent_id, 'request_mumu', { sub: 'open', indices: idx }, 240000);
    }
    if (op.error) return fail('เปิด MuMu ไม่ได้: ' + op.error);
    steps.push('เปิด ' + (op.count || 0) + ' จอ');
    for (let s = cfg.wait; s > 0; s -= 5) {
      set(OC_S('accent', '⏳ รอจอบูต ' + s + ' วิ...') + trail());
      await _sleep(Math.min(5, s) * 1000);
    }
  }
  if (cfg.arrange) {
    // เรียงจอหลังจอขึ้นแล้ว — ใช้วิธีเดียวกับปุ่มเรียงจอ (ค่าเริ่มต้น = Arrange ของ MuMu) พลาดก็ไปรัน .bat ต่อ
    set(OC_S('accent', '🔲 เรียงจอ...') + trail());
    const ar = await mcReq(a.agent_id, 'request_mumu', Object.assign({ sub: 'arrange', indices: [] }, mumuArrOpts()), 120000);
    if (ar.error) steps.push('เรียงจอไม่ได้ (' + ar.error + ')');
    else steps.push(ar.mode === 'mumu' ? 'เรียงจอ (Arrange MuMu ' + (ar.count || 0) + ' จอ)' : 'เรียงจอ ' + (ar.count || 0) + ' จอ');
  }
  set(OC_S('accent', '▶️ รัน ' + escHtml(cfg.name) + '...') + trail());
  const run = await mcReq(a.agent_id, 'request_run_file',
    { sub: 'start', base_match: cfg.base, name: cfg.name, hidden: cfg.hidden, force: true }, 60000);
  if (run.error) return fail('รัน .bat ไม่ได้: ' + run.error);
  steps.push('รัน ' + (run.name || cfg.name) + ' (PID ' + (run.pid || '?') + ')');
  set(OC_S('success', '✅ เสร็จ: ' + escHtml(steps.join(' → '))));
  if (!quiet) toast(nm + ': one-click เสร็จ', 'success');
  return true;
}

// ⬆️ อัปเดต agent ของเครื่องที่ติ๊ก (ขนาน) — เครื่องจะหลุดแล้วกลับมาเองในไม่กี่วิ
//    ต้องทำก่อนใช้คำสั่งใหม่ๆ ไม่งั้น agent เก่าจะตอบ "Unknown action: ..."
async function ocUpdateAgents() {
  const idxs = ocIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  if (!confirm(`⬆️ อัปเดต agent ${idxs.length} เครื่อง ?\n\n`
    + `แต่ละเครื่องจะดึง agent.py ตัวล่าสุดแล้วรีสตาร์ทตัวเอง\n`
    + `(หลุดจากหน้านี้แล้วกลับมาเองในไม่กี่วินาที — บอทและจอไม่ถูกแตะ)`)) return;

  const btn = document.getElementById('ocUpdBtn');
  if (btn) btn.disabled = true;
  let doneN = 0, ok = 0, fresh = 0;
  const errs = [];
  mmProgress(`⬆️ กำลังอัปเดต agent... 0/<b>${idxs.length}</b>`, 0);
  await Promise.all(idxs.map(async (i) => {
    const a = _ocAgents[i];
    const nm = a ? (a.name || a.hostname || a.agent_id) : '?';
    const el = document.getElementById('oc_status_' + i);
    if (el) el.innerHTML = OC_S('accent', '⬆️ กำลังอัปเดต agent...');
    const r = await rpc(a.agent_id, 'request_self_update', {}, 60000);
    doneN++;
    if (r && !r.error) {
      ok++;
      if (r.updated === false) { fresh++; if (el) el.innerHTML = OC_S('success', '✅ เป็นตัวล่าสุดอยู่แล้ว'); }
      else if (el) el.innerHTML = OC_S('warning', '⬆️ มีของใหม่ กำลังรีสตาร์ท agent... (รอ ~10 วิ)');
    } else {
      const msg = (r && r.error) || 'ไม่ตอบ';
      errs.push(nm + ': ' + msg);
      if (el) el.innerHTML = OC_S('danger', '❌ ' + escHtml(msg));
    }
    mmProgress(`⬆️ อัปเดต agent <b>${doneN}</b>/<b>${idxs.length}</b>`,
               Math.round(doneN * 100 / idxs.length),
               doneN === idxs.length ? (ok === idxs.length ? 'var(--success)' : 'var(--warning)') : 'var(--accent)');
  }));
  if (btn) btn.disabled = false;
  if (errs.length) alert('⚠️ อัปเดตไม่สำเร็จบางเครื่อง:\n' + errs.slice(0, 8).join('\n'));
  else toast(`อัปเดต agent เสร็จ ${ok} เครื่อง (ล่าสุดอยู่แล้ว ${fresh})`, 'success');
}

// ♻️ รีสตาร์ท Windows ของเครื่องที่ติ๊ก (ของจริง) · cancel=true = ยกเลิกคำสั่งที่ตั้งค้างไว้
async function ocRebootAll(cancel) {
  const idxs = ocIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  const d = parseInt((document.getElementById('ocRebootDelay') || {}).value || '30', 10);
  const delay = isNaN(d) ? 30 : Math.max(5, Math.min(600, d));
  const names = idxs.map(i => { const a = _ocAgents[i]; return a ? (a.name || a.hostname || a.agent_id) : '?'; });

  if (!cancel) {
    // งานนี้ย้อนกลับไม่ได้และกระทบทั้งฟลีต — ยืนยัน 2 ชั้น ชั้นหลังต้องพิมพ์เอง
    if (!confirm(`♻️ รีสตาร์ท Windows จริงๆ ${idxs.length} เครื่อง ?\n\n`
      + names.slice(0, 12).join(', ') + (names.length > 12 ? ` (และอีก ${names.length - 12})` : '')
      + `\n\nบอทและจอทั้งหมดจะถูกปิดแบบบังคับ เครื่องจะรีสตาร์ทในอีก ${delay} วินาที\n`
      + `(กด "ยกเลิกรีสตาร์ท" ได้ก่อนครบเวลา)`)) return;
    const typed = prompt(`พิมพ์  RESTART  เพื่อยืนยันรีสตาร์ท ${idxs.length} เครื่อง`);
    if ((typed || '').trim().toUpperCase() !== 'RESTART') { toast('ยกเลิกแล้ว ไม่ได้สั่งอะไร', 'info'); return; }
  }

  const btn = document.getElementById(cancel ? 'ocRebootCancelBtn' : 'ocRebootBtn');
  if (btn) btn.disabled = true;
  let ok = 0;
  const errs = [];
  mmProgress((cancel ? '✋ กำลังยกเลิก...' : '♻️ กำลังสั่งรีสตาร์ท...') + ` 0/<b>${idxs.length}</b>`, 0);
  let doneN = 0;
  await Promise.all(idxs.map(async (i) => {
    const a = _ocAgents[i];
    const nm = a ? (a.name || a.hostname || a.agent_id) : '?';
    const el = document.getElementById('oc_status_' + i);
    const r = await mcReq(a.agent_id, 'request_reboot_pc', { delay: delay, cancel: !!cancel }, 60000);
    doneN++;
    if (r && !r.error && r.success) {
      ok++;
      if (el) el.innerHTML = OC_S(cancel ? 'success' : 'warning',
        cancel ? '✋ ยกเลิกรีสตาร์ทแล้ว' : `♻️ จะรีสตาร์ทในอีก ${r.delay || delay} วิ`);
    } else {
      let msg = (r && r.error) || 'ไม่ตอบ';
      if (/unknown action/i.test(msg)) msg = 'agent เวอร์ชันเก่า — กด "⬆️ อัปเดต agent (ที่ติ๊ก)" ก่อน';
      errs.push(nm + ': ' + msg);
      if (el) el.innerHTML = OC_S('danger', '❌ ' + escHtml(msg));
    }
    mmProgress((cancel ? '✋ ยกเลิก' : '♻️ สั่งรีสตาร์ท') + ` <b>${doneN}</b>/<b>${idxs.length}</b>`,
               Math.round(doneN * 100 / idxs.length),
               doneN === idxs.length ? (ok === idxs.length ? 'var(--success)' : 'var(--warning)') : 'var(--accent)');
  }));
  if (btn) btn.disabled = false;
  if (errs.length) alert('⚠️ มีเครื่องที่ไม่สำเร็จ:\n' + errs.slice(0, 8).join('\n'));
  else toast(cancel ? `ยกเลิกรีสตาร์ทแล้ว ${ok} เครื่อง` : `สั่งรีสตาร์ทแล้ว ${ok} เครื่อง (อีก ${delay} วิ)`,
             'success');
}

async function ocRunAll() {
  if (_ocRunning) { toast('กำลังทำอยู่ รอให้รอบนี้จบก่อน', 'info'); return; }
  const cfg = ocCfg();
  if (!cfg.name) { toast('ยังไม่ได้ใส่ชื่อไฟล์ .bat ที่จะรัน', 'error'); return; }
  const idxs = ocIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  const plan = [cfg.stop ? 'หยุดบอท' : null, cfg.close ? 'ปิด MuMu' : null,
                cfg.open ? ('เปิด MuMu ' + ocScreensShort(cfg.screens) + ' + รอ ' + cfg.wait + ' วิ') : null,
                cfg.arrange ? 'เรียงจอ' : null,
                'รัน ' + cfg.base + '\\' + cfg.name].filter(Boolean).join(' → ');
  const scr = ocScreensText(cfg.screens);
  if (!scr.ok) { toast('ช่อง "จอที่จะเปิด" กรอกไม่ถูก — ว่าง = ทุกจอ, เลขเดียว = กี่จอแรก, หรือ 0-7 / 0,2,5', 'error'); return; }
  if (!confirm(`🚀 One-click ${idxs.length} เครื่อง ?\n${plan}\n\nทุกเครื่องทำพร้อมกัน — จอที่เปิดอยู่ของเครื่องพวกนั้นจะถูกปิดก่อนทั้งหมด`)) return;
  ocSaveCfg();
  _ocRunning = true;
  const btn = document.getElementById('ocGoBtn');
  if (btn) btn.disabled = true;
  let doneN = 0, ok = 0;
  mmProgress(`🚀 กำลังทำ... 0/<b>${idxs.length}</b> เครื่อง`, 0);
  await Promise.all(idxs.map(async (i) => {
    const r = await ocRunOne(i, cfg, true);
    doneN++; if (r) ok++;
    const last = doneN === idxs.length;
    mmProgress(`🚀 เสร็จ <b>${doneN}</b>/<b>${idxs.length}</b> เครื่อง`
                 + (doneN - ok ? ` · <span style="color:var(--danger)">พลาด ${doneN - ok}</span>` : ''),
               Math.round(doneN * 100 / idxs.length),
               last ? (ok === idxs.length ? 'var(--success)' : 'var(--warning)') : 'var(--accent)');
  }));
  _ocRunning = false;
  if (btn) btn.disabled = false;
  toast(`One-click เสร็จ ${ok}/${idxs.length} เครื่อง`, ok === idxs.length ? 'success' : 'info');
}

// ═══════════════════════════════════════════════════════════
//  RUN FILE — กดปุ่มเดียว ให้ทุกเครื่องเปิดไฟล์ .bat เอง (เช่น pes\login.bat)
// ═══════════════════════════════════════════════════════════
let _runGen = 0;         // เปลี่ยนทุกครั้งที่วาดหน้าใหม่ — ใช้หยุด loop โพลเก่า
let _runAgents = [];
const RUN_PROJECTS = [
  { key: 'pes', label: '⚽ pes' },
  { key: 'main', label: '🏹 main (Line Ranger)' },
  { key: 'cookie-run', label: '🍪 cookie-run' },
  { key: 'bot-tiket', label: '🎫 bot-tiket', file: 'bot-tiket\\run.bat' },
];

function runCfg() {
  const sel = document.getElementById('runProject');
  const file = document.getElementById('runFile');
  const hid = document.getElementById('runHidden');
  return {
    base: sel ? sel.value : 'pes',
    name: file ? (file.value || '').trim() : '',
    hidden: hid ? hid.checked : false,
  };
}

function runSaveCfg() {
  try { localStorage.setItem('runCfg', JSON.stringify(runCfg())); } catch (e) {}
}

function runOnProjectChange() {
  // เปลี่ยนโปรเจกต์ → เติมไฟล์เริ่มต้นของโปรเจกต์นั้นให้อัตโนมัติ (เช่น bot-tiket -> bot-tiket\run.bat)
  const sel = document.getElementById('runProject');
  const fileEl = document.getElementById('runFile');
  const proj = RUN_PROJECTS.find(p => p.key === (sel ? sel.value : ''));
  if (proj && proj.file && fileEl) {
    const defaults = ['login.bat'].concat(RUN_PROJECTS.map(p => p.file).filter(Boolean));
    const cur = (fileEl.value || '').trim();
    if (!cur || defaults.includes(cur)) fileEl.value = proj.file;
  }
  runSaveCfg();
  runLoadFiles();
}

function runIncluded() {
  const out = [];
  for (let i = 0; i < _runAgents.length; i++) {
    const cb = document.getElementById('run_inc_' + i);
    if (cb && cb.checked) out.push(i);
  }
  return out;
}

function runTickAll(v) {
  document.querySelectorAll('.run_inc').forEach(cb => { cb.checked = !!v; });
}

function openRunFileDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  _runGen++;
  _runAgents = (agentsData || []).slice();
  if (!_runAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }
  let cfg = { base: 'pes', name: 'login.bat', hidden: false };
  try { cfg = Object.assign(cfg, JSON.parse(localStorage.getItem('runCfg') || '{}')); } catch (e) {}

  const inputStyle = 'background:var(--bg-card); border:1px solid var(--border); color:var(--text-primary); border-radius:8px; padding:8px 10px';
  const projOpts = RUN_PROJECTS.map(p =>
    `<option value="${escAttr(p.key)}" ${cfg.base === p.key ? 'selected' : ''}>${escHtml(p.label)}</option>`).join('');
  const cards = _runAgents.map((a, i) => {
    const label = escHtml(a.name || a.hostname || a.agent_id);
    return `<div class="mumu-card" id="run_card_${i}">
      <div class="mumu-head">
        <label style="display:flex; align-items:center; gap:8px; cursor:pointer; font-weight:700; font-size:14px">
          <input type="checkbox" class="run_inc" id="run_inc_${i}" checked style="width:auto; margin:0">
          <span>🖥️ ${label}</span>
        </label>
        <div class="mumu-actions">
          <button class="btn btn-primary" onclick="runStart(${i})">▶️ รัน</button>
          <button class="btn btn-danger" onclick="runStop(${i})">⛔ หยุด</button>
        </div>
      </div>
      <div class="mumu-body" id="run_status_${i}"><span style="color:var(--text-dim); font-size:12px">⏳ กำลังเช็คสถานะ...</span></div>
    </div>`;
  }).join('');

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">▶️ รันไฟล์ .bat / .exe — กดทีเดียว ทุกเครื่องเปิดเอง</h2>
      <button class="btn btn-primary" onclick="openRunFileDashboard()">🔄 รีเฟรช</button>
    </div>
    <div class="pick-panel" style="margin-bottom:14px">
      <div class="pick-head">
        <span class="pick-title">⚙️ เลือกโปรเจกต์และไฟล์ที่จะรัน (ไฟล์ต้องอยู่ในโฟลเดอร์โปรเจกต์ของเครื่องลูก)</span>
      </div>
      <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center">
        <select id="runProject" class="btn project-select" style="${inputStyle}" onchange="runOnProjectChange()">${projOpts}</select>
        <input type="text" id="runFile" list="runFileList" class="dash-search" style="flex:1; min-width:200px"
               placeholder="login.bat หรือ app.exe" value="${escAttr(cfg.name)}" oninput="runSaveCfg(); runHighlightChips()">
        <datalist id="runFileList"></datalist>
        <label style="display:flex; align-items:center; gap:6px; font-size:13px; cursor:pointer; white-space:nowrap">
          <input type="checkbox" id="runHidden" ${cfg.hidden ? 'checked' : ''} style="width:auto; margin:0" onchange="runSaveCfg()"> ซ่อนหน้าต่าง
        </label>
      </div>
      <div class="pick-head" style="margin:12px 0 0">
        <button class="btn btn-primary" onclick="runStartAll()">▶️ รันทุกเครื่องที่ติ๊ก</button>
        <button class="btn btn-danger" onclick="runStopAll()">⛔ หยุดทุกเครื่องที่ติ๊ก</button>
        <span style="flex:1"></span>
        <button class="btn" onclick="runTickAll(true)">ติ๊กทุกเครื่อง</button>
        <button class="btn" onclick="runTickAll(false)">เอาออกทั้งหมด</button>
      </div>
      <div id="runFileHint" style="font-size:11px; color:var(--text-dim); margin-top:8px">
        เครื่องลูกจะเปิดไฟล์เหมือนเราดับเบิลคลิกเอง · รันได้เฉพาะ .bat .cmd .exe .py ในโฟลเดอร์โปรเจกต์เท่านั้น
      </div>
      <div id="runFileChips" style="display:flex; gap:6px; flex-wrap:wrap; margin-top:8px; max-height:96px; overflow-y:auto"></div>
    </div>
    <div class="mumu-grid">${cards}</div>`;

  runLoadFiles();
  runPollLoop(_runGen);
}

function runPickFile(name) {
  const el = document.getElementById('runFile');
  if (el) el.value = name;
  runSaveCfg();
  runHighlightChips();
}

function runHighlightChips() {
  const cur = ((document.getElementById('runFile') || {}).value || '').trim().toLowerCase();
  document.querySelectorAll('#runFileChips .run-file-chip').forEach(b => {
    const on = (b.dataset.file || '').toLowerCase() === cur;
    b.classList.toggle('btn-primary', on);
  });
}

async function runLoadFiles() {
  const cfg = runCfg();
  return _loadRunnableFiles({
    agents: _runAgents, base: cfg.base,
    listId: 'runFileList', chipsId: 'runFileChips', hintId: 'runFileHint',
    pickFn: 'runPickFile', highlightFn: runHighlightChips, includePyInList: false,
  });
}

async function runPollLoop(gen) {
  while (gen === _runGen) {
    for (let i = 0; i < _runAgents.length; i++) {
      if (gen !== _runGen || !document.getElementById('run_card_' + i)) return;
      const res = await mcReq(_runAgents[i].agent_id, 'request_run_file', { sub: 'status' }, 20000);
      if (gen !== _runGen) return;
      runRenderStatus(i, res);
    }
    await new Promise(r => setTimeout(r, 3000));
  }
}

function runRenderStatus(i, res) {
  const el = document.getElementById('run_status_' + i);
  if (!el) return;
  if (res.error) {
    el.innerHTML = `<span style="color:var(--danger); font-size:12px">❌ ${escHtml(res.error)}</span>`;
    return;
  }
  const jobs = res.jobs || [];
  if (!jobs.length) {
    el.innerHTML = '<span style="color:var(--text-dim); font-size:12px">⚪ ไม่มีไฟล์ที่กำลังรันอยู่</span>';
    return;
  }
  el.innerHTML = jobs.map(j =>
    `<div style="font-size:12px; color:var(--success)">🟢 <b>${escHtml(j.name || '')}</b> กำลังทำงาน · PID ${escHtml(String(j.pid || ''))} · เริ่ม ${escHtml(j.started || '')}</div>`
  ).join('');
}

async function runStart(i, quiet) {
  const a = _runAgents[i];
  if (!a) return;
  const cfg = runCfg();
  if (!cfg.name) { toast('ยังไม่ได้ใส่ชื่อไฟล์ที่จะรัน', 'error'); return; }
  const el = document.getElementById('run_status_' + i);
  if (el) el.innerHTML = '<span style="color:var(--accent); font-size:12px">⏳ กำลังสั่งเปิด...</span>';
  const res = await mcReq(a.agent_id, 'request_run_file',
    { sub: 'start', base_match: cfg.base, name: cfg.name, hidden: cfg.hidden }, 40000);
  const name = a.name || a.hostname || a.agent_id;
  if (res.error) {
    if (el) el.innerHTML = `<span style="color:${res.already_running ? 'var(--warning)' : 'var(--danger)'}; font-size:12px">${res.already_running ? '⚠️' : '❌'} ${escHtml(res.error)}</span>`;
    if (!quiet) toast(`${name}: ${res.error}`, res.already_running ? 'info' : 'error');
    return;
  }
  if (el) el.innerHTML = `<span style="color:var(--success); font-size:12px">🟢 เปิด <b>${escHtml(res.name || cfg.name)}</b> แล้ว · PID ${escHtml(String(res.pid || ''))}</span>`;
  if (!quiet) toast(`${name}: เปิด ${res.name || cfg.name} แล้ว`, 'success');
}

async function runStartAll() {
  const cfg = runCfg();
  if (!cfg.name) { toast('ยังไม่ได้ใส่ชื่อไฟล์ที่จะรัน', 'error'); return; }
  const idxs = runIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  if (!confirm(`▶️ สั่งรัน ${cfg.base}\\${cfg.name} ที่ ${idxs.length} เครื่อง (ขนานพร้อมกัน) ?`)) return;
  const t0 = Date.now();
  await Promise.allSettled(idxs.map(i => runStart(i, true)));
  const dt = ((Date.now() - t0) / 1000).toFixed(1);
  toast(`สั่งรันแล้ว ${idxs.length} เครื่อง (${dt}s)`, 'success');
}

async function runStop(i, quiet) {
  const a = _runAgents[i];
  if (!a) return;
  const el = document.getElementById('run_status_' + i);
  if (el) el.innerHTML = '<span style="color:var(--accent); font-size:12px">⏳ กำลังหยุด...</span>';
  const cfgStop = runCfg();
  // ส่งโปรเจกต์ไปด้วย เพื่อให้ agent กวาดฆ่า process จริงในโฟลเดอร์นั้นได้
  // แม้ตัว agent จะไม่ได้เป็นคนเปิดบอทเอง (เปิดจาก task scheduler / login.bat วนเอง)
  const res = await mcReq(a.agent_id, 'request_run_file',
    { sub: 'stop', base_match: cfgStop.base, name: cfgStop.name }, 120000);
  if (res.error) {
    if (el) el.innerHTML = `<span style="color:var(--danger); font-size:12px">❌ ${escHtml(res.error)}</span>`;
    if (!quiet) toast(res.error, 'error');
    return;
  }
  const name = a.name || a.hostname || a.agent_id;
  const stopped = res.count || 0;
  const found = res.found || 0;
  const errs = res.errors || [];
  let msg, icon, color, kind;
  if (errs.length) {                         // เจอโปรเซสแต่ฆ่าไม่สำเร็จ — บอกสาเหตุจริง
    msg = `หยุดได้ ${stopped}/${found} — ${errs.join(' · ')}`;
    icon = '❌'; color = 'var(--danger)'; kind = 'error';
  } else if (stopped > 0) {
    msg = `หยุดแล้ว ${stopped} งาน`;
    icon = '⚪'; color = 'var(--success)'; kind = 'success';
  } else {                                   // ไม่เจออะไรให้หยุดเลย
    msg = res.note || 'ไม่พบโปรเซสที่กำลังรันอยู่ในโฟลเดอร์โปรเจกต์นี้';
    icon = '⚠️'; color = 'var(--warning)'; kind = 'info';
  }
  if (el) el.innerHTML = `<span style="color:${color}; font-size:12px">${icon} ${escHtml(msg)}</span>`;
  if (!quiet) toast(`${name}: ${msg}`, kind);
}

async function runStopAll() {
  const idxs = runIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  if (!confirm(`⛔ หยุดไฟล์ที่กำลังรันอยู่ของ ${idxs.length} เครื่อง (ขนานพร้อมกัน) ?`)) return;
  const t0 = Date.now();
  await Promise.allSettled(idxs.map(i => runStop(i, true)));
  const dt = ((Date.now() - t0) / 1000).toFixed(1);
  toast(`สั่งหยุดทุกเครื่องแล้ว (${dt}s)`, 'success');
}

// ═══════════════════════════════════════════════════════════
//  CLONE MUMU — วางลิงก์ Google Drive แล้วให้ทุกเครื่อง โหลด+restore+เปิดจอ เองอัตโนมัติ
// ═══════════════════════════════════════════════════════════
let _mcChain = Promise.resolve();   // คิวยิงคำสั่งทีละตัว กัน request_sent จับ request_id ผิดตัว
let _mcGen = 0;                     // เปลี่ยนทุกครั้งที่วาดหน้าใหม่ — ใช้หยุด loop โพลเก่า
let _mcAgents = [];
let _mcJobs = {};                   // i -> state ล่าสุดของงาน clone เครื่องนั้น

function mcReq(agentId, eventName, payload, waitMs) {
  // ทุก request ของหน้านี้เข้าคิวเดียวกัน: emit -> รอ request_sent (ได้ request_id) -> ค่อยปล่อยตัวถัดไป
  // ส่วนการรอ response ปล่อยรอนอกคิวได้เลย เพราะผูกกับ request_id เฉพาะตัวแล้ว
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v || {}); } };
    _mcChain = _mcChain.then(() => new Promise((next) => {
      let sent = false;
      const onSent = (d) => {
        sent = true;
        socket.once('response_' + d.request_id, (resp) => done(resp));
        setTimeout(() => done({ error: 'หมดเวลา (เครื่องไม่ตอบ)' }), waitMs || 60000);
        next();
      };
      socket.once('request_sent', onSent);
      setTimeout(() => {
        if (!sent) { socket.off('request_sent', onSent); done({ error: 'เครื่องไม่ออนไลน์หรือไม่ตอบ' }); next(); }
      }, 8000);
      socket.emit(eventName, Object.assign({ agent_id: agentId }, payload || {}));
    }));
  });
}

function mcVal(id) { const el = document.getElementById(id); return el ? el.value : ''; }

function mcSettings() {
  let count = parseInt(mcVal('mcCount'), 10);
  if (!count || count < 1) count = 1;
  if (count > 100) count = 100;
  const lch = document.getElementById('mcLaunch');
  const cf = document.getElementById('mcCloseFirst');
  return {
    source: mcVal('mcSource') || 'server',
    name: mcVal('mcFile') || '',
    url: (mcVal('mcUrl') || '').trim(),
    host: (mcVal('mcHost') || '').trim(),
    hostFile: (mcVal('mcHostFile') || '').trim(),
    count: count,
    launch: lch ? lch.checked : true,
    close_first: cf ? cf.checked : true,
  };
}

// สลับช่องกรอกตามแหล่งไฟล์ที่เลือก
function mcToggleSource() {
  const s = mcVal('mcSource');
  const show = (id, on) => { const e = document.getElementById(id); if (e) e.style.display = on ? '' : 'none'; };
  show('mcSrcServer', s === 'server');
  show('mcSrcLink',   s === 'link');
  show('mcSrcHost',   s === 'host');
  show('mcHostHint',  s === 'host');
  mcSaveSettings();
}

// ถาม server ว่าเครื่องที่ IP นี้มีไฟล์อะไรให้ดึงบ้าง
async function mcHostFiles() {
  const host = (mcVal('mcHost') || '').trim();
  const box = document.getElementById('mcHostHint');
  if (!box) return;
  if (!host) { box.innerHTML = '<span style="color:var(--warning)">ใส่ IP เครื่องต้นทางก่อน</span>'; return; }
  box.innerHTML = '⏳ กำลังถาม...';
  const d = await new Promise((resolve) => {
    let done = false;
    socket.once('host_files', (r) => { done = true; resolve(r || {}); });
    socket.emit('request_host_files', { host: host });
    setTimeout(() => { if (!done) resolve(null); }, 8000);
  });
  if (!d) { box.innerHTML = '<span style="color:var(--warning)">ถาม server ไม่สำเร็จ</span>'; return; }
  if (d.error) { box.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(d.error)}</span>`; return; }
  const fs = d.files || [];
  const who = escHtml(d.name || host) + (d.online ? '' : ' <span style="color:var(--warning)">(ออฟไลน์อยู่)</span>');
  if (!fs.length) {
    box.innerHTML = `เครื่อง <b>${who}</b> — <span style="color:var(--warning)">ยังไม่มีไฟล์ที่โหลดครบ`
      + ` ไฟล์ที่ยังโหลดไม่จบ (.part) ดึงไม่ได้ ต้องรอให้เครื่องนั้นโหลดจบก่อน</span>`;
    return;
  }
  window._mcHostFiles = fs;
  box.innerHTML = `เครื่อง <b>${who}</b> มี ${fs.length} ไฟล์พร้อมให้ดึง — กดเพื่อใส่ชื่อ: `
    + fs.map((f, i) => `<a href="#" onclick="mcPickHostFile(${i});return false"`
        + ` style="color:var(--accent)">${escHtml(f.name)} (${(f.size / 1073741824).toFixed(2)} GB)</a>`).join(' · ');
}

function mcPickHostFile(i) {
  const f = (window._mcHostFiles || [])[i];
  const el = document.getElementById('mcHostFile');
  if (!f || !el) return;
  el.value = f.name;
  mcSaveSettings();
  toast('ใส่ชื่อไฟล์ให้แล้ว: ' + f.name, 'success');
}

// ขอรายชื่อไฟล์ backup ที่วางไว้บน server
function mcServerFiles() {
  return new Promise((resolve) => {
    let done = false;
    socket.once('mumu_files', (d) => { done = true; resolve(d || {}); });
    socket.emit('request_mumu_files', {});
    setTimeout(() => { if (!done) resolve(null); }, 8000);
  });
}

async function mcLoadServerFiles(selected) {
  const sel = document.getElementById('mcFile');
  const hint = document.getElementById('mcFileHint');
  if (!sel) return;
  const d = await mcServerFiles();
  if (!d) { if (hint) hint.innerHTML = '<span style="color:var(--warning)">ขอรายชื่อไฟล์จาก server ไม่สำเร็จ</span>'; return; }
  const files = d.files || [];
  if (!files.length) {
    sel.innerHTML = '<option value="">— ยังไม่มีไฟล์ —</option>';
    if (hint) hint.innerHTML = `ยังไม่มีไฟล์ในโฟลเดอร์ <code>${escHtml(d.folder || 'mumu-backup')}</code> — เอาไฟล์ .mumudata (หรือ .zip) ไปวางในโฟลเดอร์นี้ที่เครื่อง server แล้วกดรีเฟรช`;
    return;
  }
  sel.innerHTML = files.map(f => {
    const gb = (f.size / 1073741824).toFixed(2);
    const where = f.source === 'peer' ? ` — 📡 อยู่บนเครื่องลูก ${f.peers} เครื่อง` : '';
    return `<option value="${escAttr(f.name)}" ${f.name === selected ? 'selected' : ''}>${escHtml(f.name)} (${gb} GB)${where}</option>`;
  }).join('');
  if (hint) {
    const nPeer = files.filter(f => f.source === 'peer').length;
    const nSrv = files.length - nPeer;
    hint.innerHTML = `พบ ${nSrv} ไฟล์บน server <code>${escHtml(d.folder || '')}</code>`
      + (nPeer ? ` · อีก ${nPeer} ไฟล์อยู่บนเครื่องลูกแล้ว (📡 เลือกได้เลย ไม่ต้องเอาเข้า server)` : '')
      + ` · เครื่องลูกจะดูดจากเพื่อนวง LAN เดียวกันก่อนเสมอ ไม่ออกเน็ตนอก ไม่ติดโควต้า`;
  }
}

function mcSaveSettings() {
  try { localStorage.setItem('mcCfg', JSON.stringify(mcSettings())); } catch (e) {}
}

function mcIncluded() {
  const out = [];
  for (let i = 0; i < _mcAgents.length; i++) {
    const cb = document.getElementById('mc_inc_' + i);
    if (cb && cb.checked) out.push(i);
  }
  return out;
}

function mcTickAll(v) {
  document.querySelectorAll('.mc_inc').forEach(cb => { cb.checked = !!v; });
}

function openMumuCloneDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  _mcGen++;
  _mcJobs = {};
  _mcAgents = (agentsData || []).slice();
  if (!_mcAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }
  let cfg = { source: 'server', name: '', url: '', count: 5, launch: true, close_first: true };
  try { cfg = Object.assign(cfg, JSON.parse(localStorage.getItem('mcCfg') || '{}')); } catch (e) {}

  const inputStyle = 'background:var(--bg-card); border:1px solid var(--border); color:var(--text-primary); border-radius:8px';
  const cards = _mcAgents.map((a, i) => {
    const label = escHtml(a.name || a.hostname || a.agent_id);
    return `<div class="mumu-card" id="mc_card_${i}">
      <div class="mumu-head">
        <label style="display:flex; align-items:center; gap:8px; cursor:pointer; font-weight:700; font-size:14px">
          <input type="checkbox" class="mc_inc" id="mc_inc_${i}" checked style="width:auto; margin:0">
          <span>🖥️ ${label}</span>
        </label>
        <div class="mumu-actions">
          <button class="btn btn-primary" onclick="mcStart(${i})">🚀 เริ่ม</button>
          <button class="btn" onclick="mcOpenAll(${i})">▶️ เปิดทุกจอ</button>
          <button class="btn btn-danger" onclick="mcKill(${i})">💀 Kill MuMu</button>
          <button class="btn btn-danger" onclick="mcDeleteAll(${i})">🗑️ ลบทุกจอ</button>
          <button class="btn" onclick="mcCancel(${i})">✖ ยกเลิก</button>
        </div>
      </div>
      <div class="mumu-body" id="mc_status_${i}"><span style="color:var(--text-dim); font-size:12px">⏳ กำลังเช็คสถานะ...</span></div>
      <div class="progress-bar" id="mc_bar_${i}" style="margin-top:8px; display:none"><div class="progress-fill" id="mc_fill_${i}" style="width:0%"></div></div>
      <div id="mc_insts_${i}" style="font-size:12px; color:var(--text-secondary); margin-top:8px">⏳ กำลังเช็คจำนวนจอ...</div>
      <div id="mc_cache_${i}" style="font-size:11px; color:var(--text-dim); margin-top:6px"></div>
    </div>`;
  }).join('');

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🧬 Clone MuMu — วางลิงก์แล้วให้ทุกเครื่องทำเองอัตโนมัติ</h2>
      <button class="btn btn-primary" onclick="openMumuCloneDashboard()">🔄 รีเฟรช</button>
    </div>
    <div class="pick-panel" style="margin-bottom:14px">
      <div class="pick-head">
        <span class="pick-title">⚙️ ตั้งค่า — เลือกไฟล์ .mumudata (หรือ .zip ที่มี .mumudata ข้างใน) ที่จะให้ทุกเครื่องเอาไป restore</span>
      </div>
      <div id="mcHostHint" style="font-size:12px; color:var(--text-dim); margin-bottom:8px; display:${cfg.source === 'host' ? '' : 'none'}">
        กด "🔍 ดูไฟล์" เพื่อดูว่าเครื่องปลายทางมีไฟล์อะไรที่โหลดครบแล้วบ้าง
      </div>
      <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center">
        <select id="mcSource" class="btn project-select" style="${inputStyle}" onchange="mcToggleSource()">
          <option value="server" ${cfg.source !== 'link' ? 'selected' : ''}>📁 ไฟล์บน server (แนะนำ)</option>
          <option value="link" ${cfg.source === 'link' ? 'selected' : ''}>🔗 ลิงก์ภายนอก</option>
          <option value="host" ${cfg.source === 'host' ? 'selected' : ''}>📡 ดึงจากเครื่องที่ระบุ IP</option>
        </select>
        <span id="mcSrcServer" style="flex:1; min-width:260px; ${cfg.source === 'server' ? '' : 'display:none'}">
          <select id="mcFile" class="btn project-select" style="${inputStyle}; width:100%" onchange="mcSaveSettings()">
            <option value="">— กำลังโหลดรายชื่อไฟล์ —</option>
          </select>
        </span>
        <span id="mcSrcHost" style="flex:1; min-width:380px; display:${cfg.source === 'host' ? 'flex' : 'none'}; gap:8px">
          <input type="text" id="mcHost" class="dash-search" style="flex:0 0 190px"
                 placeholder="100.73.104.54 (หรือ ip:port)" value="${escAttr(cfg.host || '')}" oninput="mcSaveSettings()">
          <input type="text" id="mcHostFile" class="dash-search" style="flex:1; min-width:150px"
                 placeholder="ชื่อไฟล์ เช่น pes.mumudata" value="${escAttr(cfg.hostFile || '')}" oninput="mcSaveSettings()">
          <button class="btn" style="white-space:nowrap" onclick="mcHostFiles()">🔍 ดูไฟล์</button>
        </span>
        <span id="mcSrcLink" style="flex:1; min-width:260px; ${cfg.source === 'link' ? '' : 'display:none'}">
          <input type="text" id="mcUrl" class="dash-search" style="width:100%" placeholder="https://drive.google.com/file/d/... หรือลิงก์ดาวน์โหลดตรง" value="${escAttr(cfg.url)}" oninput="mcSaveSettings()">
        </span>
        <label style="display:flex; align-items:center; gap:6px; font-size:13px; white-space:nowrap">จำนวนจอ/เครื่อง
          <input type="number" id="mcCount" min="1" max="100" value="${parseInt(cfg.count, 10) || 5}" style="width:70px; padding:6px 8px; ${inputStyle}" onchange="mcSaveSettings()">
        </label>
        <label style="display:flex; align-items:center; gap:6px; font-size:13px; cursor:pointer; white-space:nowrap">
          <input type="checkbox" id="mcLaunch" ${cfg.launch ? 'checked' : ''} style="width:auto; margin:0" onchange="mcSaveSettings()"> เปิดจอเลยหลังเสร็จ
        </label>
        <label style="display:flex; align-items:center; gap:6px; font-size:13px; cursor:pointer; white-space:nowrap"
               title="ปิดหน้าต่าง MuMu ทั้งหมดก่อน แล้วสร้างจอผ่านคำสั่งล้วนๆ — กันอาการค้างที่ Creating device">
          <input type="checkbox" id="mcCloseFirst" ${cfg.close_first !== false ? 'checked' : ''} style="width:auto; margin:0" onchange="mcSaveSettings()"> ปิด MuMu ก่อนเริ่ม (แนะนำ)
        </label>
      </div>
      <div class="pick-head" style="margin:12px 0 0">
        <button class="btn btn-primary" onclick="mcStartAll()">🚀 เริ่มทุกเครื่องที่ติ๊ก</button>
        <button class="btn" onclick="mcOpenAllEvery()">▶️ เปิดทุกจอ (ทุกเครื่องที่ติ๊ก)</button>
        <button class="btn btn-danger" onclick="mcKillEvery()">💀 Kill MuMu (ทุกเครื่องที่ติ๊ก)</button>
        <button class="btn btn-danger" onclick="mcDeleteAllEvery()">🗑️ ลบทุกจอ (ทุกเครื่องที่ติ๊ก)</button>
        <button class="btn" onclick="mcCacheClearEvery()">🧹 ลบไฟล์ที่โหลดไว้</button>
        <span style="flex:1"></span>
        <button class="btn" onclick="mcTickAll(true)">ติ๊กทุกเครื่อง</button>
        <button class="btn" onclick="mcTickAll(false)">เอาออกทั้งหมด</button>
      </div>
      <div id="mcFileHint" style="font-size:11px; color:var(--text-dim); margin-top:8px"></div>
      <div style="font-size:11px; color:var(--text-dim); margin-top:4px">
        แต่ละเครื่องจะทำเอง: ⬇️ โหลดไฟล์ → ⚙️ restore สร้างจอใหม่ตามจำนวนที่ตั้ง → ▶️ เปิดจอพร้อมใช้งาน · ไฟล์ที่เคยโหลดแล้วขนาดตรงกันจะไม่โหลดซ้ำ
      </div>
    </div>
    <div class="pick-panel" id="mcBulk" style="display:none; margin-bottom:14px">
      <div style="display:flex; justify-content:space-between; gap:10px; font-size:13px; margin-bottom:6px">
        <span id="mcBulkMsg" style="color:var(--text-secondary)"></span>
        <span id="mcBulkPct" style="color:var(--accent); font-weight:700; white-space:nowrap"></span>
      </div>
      <div class="progress-bar"><div class="progress-fill" id="mcBulkBar" style="width:0%"></div></div>
    </div>
    <div class="mumu-grid">${cards}</div>`;

  mcLoadServerFiles(cfg.name);   // ดึงรายชื่อไฟล์ backup ที่วางไว้บน server
  mcPollLoop(_mcGen);        // โพลสถานะงานวนไปเรื่อยๆ จนออกจากหน้า
  mcLoadInstsAll(_mcGen);    // เช็คจำนวนจอของทุกเครื่องรอบแรก
}

async function mcPollLoop(gen) {
  while (gen === _mcGen) {
    for (let i = 0; i < _mcAgents.length; i++) {
      if (gen !== _mcGen || !document.getElementById('mc_card_' + i)) return;
      const res = await mcReq(_mcAgents[i].agent_id, 'request_mumu_clone', { sub: 'status' }, 20000);
      if (gen !== _mcGen) return;
      mcRenderStatus(i, res);
    }
    await new Promise(r => setTimeout(r, 2500));
  }
}

async function mcLoadInstsAll(gen) {
  for (let i = 0; i < _mcAgents.length; i++) {
    if (gen !== _mcGen) return;
    await mcLoadInsts(i);
    if (gen !== _mcGen) return;
    await mcCacheInfo(i);     // ไฟล์ที่โหลดไว้ + เนื้อที่ว่าง (ไว้เตือนก่อน MuMu ค้าง)
  }
}

async function mcLoadInsts(i) {
  const a = _mcAgents[i];
  if (!a || !document.getElementById('mc_insts_' + i)) return;
  const res = await mcReq(a.agent_id, 'request_mumu', { sub: 'list' }, 30000);
  const box = document.getElementById('mc_insts_' + i);
  if (!box) return;
  if (res.error) {
    box.innerHTML = `<span style="color:var(--warning)">จอ: เช็คไม่ได้ — ${escHtml(res.error)}</span>`;
    return;
  }
  const insts = res.instances || [];
  const running = insts.filter(x => x.running).length;
  box.innerHTML = `🖥️ มีอยู่ <b>${insts.length}</b> จอ · เปิดอยู่ <b style="color:var(--success)">${running}</b> จอ`;
}

const MC_ACTIVE = ['downloading', 'restoring', 'launching'];

// ── แถบรวมด้านบน: บอกว่างานทั้งฟลีตไปถึงไหนแล้ว ──
function mcBulk(msg, pct, color) {
  const box = document.getElementById('mcBulk');
  if (!box) return;
  box.style.display = '';
  document.getElementById('mcBulkMsg').innerHTML = msg;
  document.getElementById('mcBulkPct').textContent = pct >= 0 ? pct + '%' : '';
  const bar = document.getElementById('mcBulkBar');
  bar.style.width = Math.max(0, Math.min(100, pct < 0 ? 0 : pct)) + '%';
  bar.style.background = color || 'var(--accent)';
}

function mcBulkHide() {
  const box = document.getElementById('mcBulk');
  if (box) box.style.display = 'none';
}

// รวมสถานะ clone ของทุกเครื่องเป็นแถบเดียว (เรียกทุกครั้งที่มีสถานะเครื่องไหนอัปเดต)
function mcUpdateAggregate() {
  if (_mcBulkBusy) return;      // ระหว่างงานลบ/เปิด ให้แถบแสดงงานนั้นแทน ไม่ต้องแย่งกัน
  const states = Object.values(_mcJobs).filter(s => s && s.status && s.status !== 'idle');
  if (!states.length) { mcBulkHide(); return; }
  const active = states.filter(s => MC_ACTIVE.indexOf(s.status) !== -1).length;
  const finished = states.filter(s => s.status === 'done').length;
  const failed = states.filter(s => s.status === 'failed' || s.status === 'cancelled').length;
  const scrDone = states.reduce((a, s) => a + (s.done || 0), 0);
  const scrTotal = states.reduce((a, s) => a + (s.count || 0), 0);
  const pct = scrTotal ? Math.round(scrDone * 100 / scrTotal) : 0;
  const parts = [`🧬 clone เสร็จแล้ว <b>${finished}</b>/<b>${states.length}</b> เครื่อง`];
  if (active) parts.push(`⏳ กำลังทำ <b>${active}</b> เครื่อง`);
  if (failed) parts.push(`<span style="color:var(--danger)">❌ ล้มเหลว ${failed}</span>`);
  parts.push(`จอที่ restore แล้ว <b>${scrDone}</b>/<b>${scrTotal}</b> จอ`);
  mcBulk(parts.join(' · '), pct, active ? 'var(--accent)' : 'var(--success)');
}

let _mcBulkBusy = false;   // true ระหว่างงาน ลบ/เปิด ทุกเครื่อง

function mcRenderStatus(i, res) {
  const el = document.getElementById('mc_status_' + i);
  const bar = document.getElementById('mc_bar_' + i);
  const fill = document.getElementById('mc_fill_' + i);
  if (!el) return;
  if (res.error) {
    el.innerHTML = `<span style="color:var(--danger); font-size:12px">❌ ${escHtml(res.error)}</span>`;
    if (bar) bar.style.display = 'none';
    _mcJobs[i] = null;
    return;
  }
  const st = res.state || {};
  const prev = _mcJobs[i];
  _mcJobs[i] = st;
  const active = MC_ACTIVE.indexOf(st.status) !== -1;
  let html = '';
  let pct = -1;

  if (st.status === 'idle') {
    html = '<span style="color:var(--text-dim)">ยังไม่มีงาน — ตั้งค่าด้านบนแล้วกด 🚀 เริ่ม</span>';
  } else if (st.status === 'downloading') {
    const mb = (st.downloaded || 0) / 1048576;
    if (st.total) {
      pct = Math.min(100, Math.round((st.downloaded || 0) * 100 / st.total));
      html = `<span style="color:var(--accent)">⬇️ ${escHtml(st.message || 'กำลังดาวน์โหลด...')} — ${mb.toLocaleString(undefined, {maximumFractionDigits: 0})}/${(st.total / 1048576).toLocaleString(undefined, {maximumFractionDigits: 0})} MB (${pct}%)</span>`;
    } else {
      html = `<span style="color:var(--accent)">⬇️ ${escHtml(st.message || 'กำลังดาวน์โหลด...')} — ${mb.toLocaleString(undefined, {maximumFractionDigits: 0})} MB</span>`;
    }
  } else if (st.status === 'restoring') {
    pct = st.count ? Math.round((st.done || 0) * 100 / st.count) : 0;
    html = `<span style="color:var(--accent)">⚙️ ${escHtml(st.message || 'กำลัง restore...')} — เสร็จแล้ว ${st.done || 0}/${st.count || 0} จอ</span>`;
  } else if (st.status === 'launching') {
    pct = 100;
    html = `<span style="color:var(--accent)">▶️ ${escHtml(st.message || 'กำลังเปิดจอ...')}</span>`;
  } else if (st.status === 'done') {
    const idxs = (st.new_indexes || []).join(', ');
    html = `<span style="color:var(--success)">✅ ${escHtml(st.message || 'เสร็จแล้ว')}${idxs ? ' · จอใหม่: #' + escHtml(idxs) : ''}</span>`;
  } else if (st.status === 'cancelled') {
    html = `<span style="color:var(--warning)">⚠️ ${escHtml(st.message || 'ยกเลิกแล้ว')}</span>`;
  } else if (st.status === 'failed') {
    html = `<span style="color:var(--danger)">❌ ${escHtml(st.message || 'ล้มเหลว')}</span>`;
  } else {
    html = `<span style="color:var(--text-dim)">${escHtml(st.status || '?')}</span>`;
  }
  if (st.errors && st.errors.length) {
    html += `<div style="color:var(--danger); font-size:11px; margin-top:4px">${st.errors.map(e => escHtml(e)).join('<br>')}</div>`;
  }
  el.innerHTML = `<div style="font-size:12px">${html}</div>`;
  if (bar && fill) {
    bar.style.display = pct >= 0 ? '' : 'none';
    if (pct >= 0) fill.style.width = pct + '%';
  }

  // งานเพิ่งจบในรอบนี้ -> รีเฟรชจำนวนจอของเครื่องนั้น
  if (prev && MC_ACTIVE.indexOf(prev.status) !== -1 && !active) mcLoadInsts(i);
  mcUpdateAggregate();
}

// ตรวจว่าเลือกไฟล์/ลิงก์ครบหรือยัง คืนข้อความเตือนถ้ายังไม่ครบ
function mcMissing(s) {
  if (s.source === 'server') return s.name ? '' : 'ยังไม่ได้เลือกไฟล์ backup บน server';
  if (s.source === 'host') {
    if (!s.host) return 'ยังไม่ได้ใส่ IP เครื่องต้นทาง';
    if (!s.hostFile) return 'ยังไม่ได้ใส่ชื่อไฟล์ที่จะดึง';
    return '';
  }
  return s.url ? '' : 'ยังไม่ได้วางลิงก์ดาวน์โหลด';
}

// โหมด host ใช้ชื่อไฟล์จากช่องที่พิมพ์เอง ไม่ใช่จากดรอปดาวน์ไฟล์บน server
function mcPayload(s) {
  return { sub: 'start', source: s.source,
           name: s.source === 'host' ? s.hostFile : s.name,
           host: s.host, url: s.url, count: s.count,
           launch: s.launch, close_first: s.close_first };
}

async function mcStart(i, quiet) {
  const a = _mcAgents[i];
  if (!a) return;
  const s = mcSettings();
  const miss = mcMissing(s);
  if (miss) { toast(miss, 'error'); return; }
  mcSaveSettings();
  const el = document.getElementById('mc_status_' + i);
  if (el) el.innerHTML = '<span style="color:var(--accent); font-size:12px">⏳ กำลังสั่งงาน...</span>';
  const res = await mcReq(a.agent_id, 'request_mumu_clone', mcPayload(s), 30000);
  if (res.error) {
    if (el) el.innerHTML = `<span style="color:var(--danger); font-size:12px">❌ ${escHtml(res.error)}</span>`;
    if (!quiet) toast(`${a.name || a.hostname || a.agent_id}: ${res.error}`, 'error');
    return;
  }
  if (!quiet) toast(`สั่งงาน ${a.name || a.hostname || a.agent_id} แล้ว (${s.count} จอ)`, 'success');
}

async function mcStartAll() {
  const s = mcSettings();
  const miss = mcMissing(s);
  if (miss) { toast(miss, 'error'); return; }
  const idxs = mcIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  const src = s.source === 'server' ? `ไฟล์บน server: ${s.name}`
          : s.source === 'host'   ? `ดึงจากเครื่อง ${s.host} · ไฟล์ ${s.hostFile}`
          : 'ลิงก์ภายนอก';
  if (!confirm(`🚀 เริ่ม clone ${s.count} จอ/เครื่อง ที่ ${idxs.length} เครื่อง ?\n${src}\nแต่ละเครื่องจะโหลดไฟล์เองแล้ว restore อัตโนมัติ`)) return;
  _mcBulkBusy = true;
  for (let n = 0; n < idxs.length; n++) {
    mcBulk(`🚀 กำลังสั่งงาน... <b>${n}</b>/<b>${idxs.length}</b> เครื่อง`,
           Math.round(n * 100 / idxs.length));
    await mcStart(idxs[n], true);
  }
  _mcBulkBusy = false;
  mcBulk(`🚀 สั่งงานครบ <b>${idxs.length}</b> เครื่องแล้ว — กำลังรอผล...`, 100);
  toast(`สั่งงานแล้ว ${idxs.length} เครื่อง — ดูความคืบหน้ารวมได้ที่แถบด้านบน`, 'success');
}

async function mcCancel(i) {
  const a = _mcAgents[i];
  if (!a) return;
  const res = await mcReq(a.agent_id, 'request_mumu_clone', { sub: 'cancel' }, 20000);
  if (res.error) { toast(res.error, 'error'); return; }
  toast('สั่งยกเลิกแล้ว (จอที่ restore ไปแล้วจะยังอยู่)', 'info');
}

async function mcOpenAll(i, quiet) {
  const a = _mcAgents[i];
  if (!a) return;
  const box = document.getElementById('mc_insts_' + i);
  if (box) box.innerHTML = '<span style="color:var(--accent)">⏳ กำลังสั่งเปิดทุกจอ...</span>';
  const res = await mcReq(a.agent_id, 'request_mumu', { sub: 'open_all' }, 240000);
  if (res.error) {
    const b = document.getElementById('mc_insts_' + i);
    if (b) b.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`;
    if (!quiet) toast(res.error, 'error');
    return res;
  }
  if (!quiet) toast(`สั่งเปิดทุกจอแล้ว (${res.count || 0} จอ)`, 'success');
  setTimeout(() => mcLoadInsts(i), 4000);
  return res;
}

// ── 💀 บังคับปิด MuMu ทุก process (ใช้ตอนค้างจนกดปิดเองไม่ได้) ──
async function mcKill(i, quiet) {
  const a = _mcAgents[i];
  if (!a) return;
  if (!quiet && !confirm(`💀 บังคับปิด MuMu ทั้งหมดของ ${a.name || a.agent_id} ?\nจอที่เปิดอยู่จะถูกปิดทันที`)) return;
  const b = document.getElementById('mc_insts_' + i);
  if (b) b.innerHTML = '<span style="color:var(--accent)">⏳ กำลังปิด MuMu...</span>';
  const res = await mcReq(a.agent_id, 'request_mumu', { sub: 'close' }, 300000);
  if (res.error) {
    if (b) b.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`;
    if (!quiet) toast(res.error, 'error');
    return res;
  }
  if (b) b.innerHTML = `<span style="color:var(--success)">✅ ปิด MuMu แล้ว ${res.count || 0} process</span>`;
  if (!quiet) toast(`ปิด MuMu แล้ว ${res.count || 0} process`, 'success');
  setTimeout(() => mcLoadInsts(i), 2500);
  return res;
}

async function mcKillEvery() {
  const idxs = mcIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  if (!confirm(`💀 บังคับปิด MuMu ทั้งหมดของ ${idxs.length} เครื่อง ?`)) return;
  _mcBulkBusy = true;
  let killed = 0;
  for (let n = 0; n < idxs.length; n++) {
    mcBulk(`💀 กำลังปิด MuMu... เครื่องที่ <b>${n + 1}</b>/<b>${idxs.length}</b> · ปิดไปแล้ว <b>${killed}</b> process`,
           Math.round(n * 100 / idxs.length), 'var(--danger)');
    const res = await mcKill(idxs[n], true);
    killed += (res && res.count) || 0;
  }
  _mcBulkBusy = false;
  mcBulk(`✅ ปิด MuMu ครบ <b>${idxs.length}</b> เครื่อง · รวม <b>${killed}</b> process`, 100, 'var(--danger)');
  toast(`ปิด MuMu แล้ว รวม ${killed} process`, 'success');
}

// ── 🧹 ไฟล์ backup ที่โหลดเก็บไว้ในเครื่องลูก (บอกที่อยู่ + ลบคืนเนื้อที่) ──
function mcFmtGB(n) { return (n / 1073741824).toFixed(1) + ' GB'; }

async function mcCacheInfo(i) {
  const a = _mcAgents[i];
  const el = document.getElementById('mc_cache_' + i);
  if (!a || !el) return;
  const res = await mcReq(a.agent_id, 'request_mumu_clone', { sub: 'cache_list' }, 30000);
  if (res.error) { el.innerHTML = `<span style="color:var(--danger)">${escHtml(res.error)}</span>`; return; }
  const files = res.files || [];
  const low = res.mumu_free && res.mumu_free < 10737418240;   // เหลือน้อยกว่า 10 GB = เสี่ยง MuMu ค้าง
  el.innerHTML =
    `💾 ไฟล์ที่โหลดไว้: <b>${files.length}</b> ไฟล์ (${mcFmtGB(res.total || 0)})` +
    (files.length ? ` — ${files.map(f => escHtml(f.name) + (f.partial ? ' <i>(ยังไม่ครบ)</i>' : '')).join(', ')}` : '') +
    `<br>📁 <code>${escHtml(res.folder || '')}</code>` +
    ` · ว่างในไดรฟ์ MuMu: <b style="color:${low ? 'var(--danger)' : 'var(--success)'}">${mcFmtGB(res.mumu_free || 0)}</b>` +
    (low ? ' ⚠️ เนื้อที่เหลือน้อย เสี่ยง MuMu ค้างตอนสร้างจอ' : '') +
    (files.length ? ` <a href="#" onclick="mcCacheClear(${i});return false" style="color:var(--danger)">[ลบไฟล์]</a>` : '');
}

async function mcCacheClear(i, quiet) {
  const a = _mcAgents[i];
  if (!a) return;
  if (!quiet && !confirm(`🧹 ลบไฟล์ backup ที่โหลดเก็บไว้ในเครื่อง ${a.name || a.agent_id} ?\n(จอที่ restore ไปแล้วไม่หาย ลบแค่ไฟล์ต้นฉบับที่โหลดมา)`)) return;
  const res = await mcReq(a.agent_id, 'request_mumu_clone', { sub: 'cache_clear' }, 60000);
  if (res.error) { if (!quiet) toast(res.error, 'error'); return res; }
  if (!quiet) toast(`ลบ ${(res.deleted || []).length} ไฟล์ คืนเนื้อที่ ${mcFmtGB(res.freed || 0)}`, 'success');
  mcCacheInfo(i);
  return res;
}

async function mcCacheClearEvery() {
  const idxs = mcIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  if (!confirm(`🧹 ลบไฟล์ backup ที่โหลดไว้ของ ${idxs.length} เครื่อง ?\n(จอที่ restore แล้วไม่หาย — ลบแค่ไฟล์ต้นฉบับเพื่อคืนเนื้อที่)`)) return;
  _mcBulkBusy = true;
  let freed = 0, n_files = 0;
  for (let n = 0; n < idxs.length; n++) {
    mcBulk(`🧹 กำลังลบไฟล์ที่โหลดไว้... เครื่องที่ <b>${n + 1}</b>/<b>${idxs.length}</b> · คืนแล้ว <b>${mcFmtGB(freed)}</b>`,
           Math.round(n * 100 / idxs.length));
    const res = await mcCacheClear(idxs[n], true);
    if (res && !res.error) { freed += res.freed || 0; n_files += (res.deleted || []).length; }
  }
  _mcBulkBusy = false;
  mcBulk(`✅ ลบไฟล์ที่โหลดไว้ <b>${n_files}</b> ไฟล์ · คืนเนื้อที่รวม <b>${mcFmtGB(freed)}</b>`, 100);
  toast(`คืนเนื้อที่รวม ${mcFmtGB(freed)}`, 'success');
}

async function mcOpenAllEvery() {
  const idxs = mcIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  if (!confirm(`▶️ เปิด MuMu ทุกจอของ ${idxs.length} เครื่อง ?`)) return;
  _mcBulkBusy = true;
  let opened = 0, fail = 0;
  for (let n = 0; n < idxs.length; n++) {
    const nm = escHtml(_mcAgents[idxs[n]] ? (_mcAgents[idxs[n]].name || _mcAgents[idxs[n]].agent_id) : '');
    mcBulk(`▶️ กำลังเปิดจอ... เครื่องที่ <b>${n + 1}</b>/<b>${idxs.length}</b> (${nm}) · เปิดไปแล้ว <b>${opened}</b> จอ`,
           Math.round(n * 100 / idxs.length), 'var(--success)');
    const res = await mcOpenAll(idxs[n], true);
    if (res && res.error) fail++; else opened += (res && res.count) || 0;
  }
  _mcBulkBusy = false;
  mcBulk(`✅ เปิดจอครบ <b>${idxs.length}</b> เครื่อง · รวม <b>${opened}</b> จอ` +
         (fail ? ` · <span style="color:var(--danger)">ล้มเหลว ${fail} เครื่อง</span>` : ''), 100, 'var(--success)');
  toast(`สั่งเปิดทุกจอแล้ว รวม ${opened} จอ`, 'success');
}

async function mcDeleteAll(i, skipConfirm) {
  const a = _mcAgents[i];
  if (!a) return;
  const name = a.name || a.hostname || a.agent_id;
  if (!skipConfirm && !confirm(`🗑️ ลบ MuMu ทุกจอที่เครื่อง "${name}" ?\n(ปิด MuMu ทั้งหมดก่อน แล้วลบทุก instance — ข้อมูลในจอหายถาวร)`)) return;
  const box = document.getElementById('mc_insts_' + i);
  if (box) box.innerHTML = '<span style="color:var(--accent)">⏳ กำลังลบทุกจอ... (อาจใช้เวลาสักพัก)</span>';
  const res = await mcReq(a.agent_id, 'request_mumu', { sub: 'delete_all' }, 600000);
  const b = document.getElementById('mc_insts_' + i);
  if (res.error) {
    if (b) b.innerHTML = `<span style="color:var(--danger)">❌ ${escHtml(res.error)}</span>`;
    if (!skipConfirm) toast(`${name}: ${res.error}`, 'error');
    return res;
  }
  if (b) {
    b.innerHTML = res.warning
      ? `<span style="color:var(--warning)">⚠️ ลบแล้ว ${res.deleted || 0} จอ — ${escHtml(res.warning)}</span>`
      : `<span style="color:var(--success)">✅ ลบแล้ว ${res.deleted || 0} จอ</span>`;
  }
  if (!skipConfirm) toast(`${name}: ลบแล้ว ${res.deleted || 0} จอ`, 'success');
  setTimeout(() => mcLoadInsts(i), 2500);
  return res;
}

async function mcDeleteAllEvery() {
  const idxs = mcIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'info'); return; }
  if (!confirm(`🗑️ ลบ MuMu ทุกจอของ ${idxs.length} เครื่อง ?\nข้อมูลทุกจอจะหายถาวร!`)) return;
  if (!confirm('ยืนยันอีกครั้ง: ลบทุกจอ ทุกเครื่องที่ติ๊ก จริงๆ ?')) return;
  _mcBulkBusy = true;
  let del = 0, fail = 0;
  for (let n = 0; n < idxs.length; n++) {
    const nm = escHtml(_mcAgents[idxs[n]] ? (_mcAgents[idxs[n]].name || _mcAgents[idxs[n]].agent_id) : '');
    mcBulk(`🗑️ กำลังลบ... เครื่องที่ <b>${n + 1}</b>/<b>${idxs.length}</b> (${nm}) · ลบไปแล้ว <b>${del}</b> จอ`,
           Math.round(n * 100 / idxs.length), 'var(--danger)');
    const res = await mcDeleteAll(idxs[n], true);
    if (res && res.error) fail++; else del += (res && res.deleted) || 0;
  }
  _mcBulkBusy = false;
  mcBulk(`✅ ลบครบ <b>${idxs.length}</b> เครื่อง · รวม <b>${del}</b> จอ` +
         (fail ? ` · <span style="color:var(--danger)">ล้มเหลว ${fail} เครื่อง</span>` : ''), 100, 'var(--danger)');
  toast(`ลบทุกจอเสร็จแล้ว รวม ${del} จอ`, 'success');
}

// ═══════════════════════════════════════════════════════════
//  DASHBOARD COOKIE-RUN (ดึงชื่อ id จากโฟลเดอร์ id-found)
// ═══════════════════════════════════════════════════════════
function listIdsOnAgent(agentId) {
  return rpc(agentId, 'request_list_ids',
    { subpath: 'id-found', base_match: 'cookie-run' }, 0)
    .then(r => { if (r && r.error) throw new Error(r.error); return r; });
}

async function openCookieDashboard() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  const allAgents = agentsData || [];
  if (cookieScope !== 'ALL' && !allAgents.some(a => a.agent_id === cookieScope)) cookieScope = 'ALL';
  const agents = cookieScope === 'ALL' ? allAgents : allAgents.filter(a => a.agent_id === cookieScope);

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🍪 Dashboard Cookie-Run — id-found</h2>
      ${pcSelectHtml(cookieScope, 'cookieScope=this.value; openCookieDashboard()')}
      <button class="btn btn-primary" onclick="openCookieDashboard()">🔄 รีเฟรช</button>
    </div>
    ${dashLoaderHtml(agents)}`;

  if (!allAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }

  const idMap = {};   // idName -> [machine, ...]
  let grandTotal = 0, onlineCount = 0;
  const perAgent = [];

  for (const a of agents) {
    const mname = a.name || a.hostname || a.agent_id;
    try {
      const res = await listIdsOnAgent(a.agent_id);
      onlineCount++;
      let accepted = 0;
      (res.ids || []).forEach(rawId => {
        const id = String(rawId)
          .replace(/\[[^\]]*\]/g, '')  // ลบส่วน [ ... ] ทั้งก้อน เช่น Trader+[BYSWR6250] -> Trader+
          .replace(/[\[\]]/g, '')       // เก็บกวาดวงเล็บที่ค้างข้างเดียว (ถ้ามี)
          .replace(/\d+$/, '')          // ตัดเลขท้ายออก เช่น +CHNVX1752 -> +CHNVX
          .trim();
        if (!id) return;
        accepted++;
        if (!idMap[id]) idMap[id] = [];
        idMap[id].push(mname);
      });
      grandTotal += accepted;
      perAgent.push({ name: mname, total: accepted, exists: res.exists });
    } catch (e) {
      perAgent.push({ name: mname, error: String(e.message || e) });
    }
  }
  renderCookieDashboard(idMap, grandTotal, perAgent, agents.length, onlineCount);
}

function renderCookieDashboard(idMap, grandTotal, perAgent, totalMachines, onlineCount) {
  const content = document.getElementById('contentArea');
  const ids = Object.keys(idMap).sort((a, b) => a.localeCompare(b));
  const uniqueCount = ids.length;
  const cards = ids.length ? ids.map(id => {
    const machines = idMap[id];
    const uniqMachines = [...new Set(machines)];
    const machineLabel = uniqMachines.join(', ');
    const dup = machines.length > 1;
    return `
    <div class="id-card" data-name="${escHtml(id)}">
      <div class="id-name-big" title="${escHtml(id)}">🍪 ${escHtml(id)}${dup ? `<span class="id-badge">×${machines.length}</span>` : ''}</div>
      <div class="id-machine" title="${escHtml(machineLabel)}">🖥️ ${escHtml(machineLabel)}</div>
    </div>`;
  }).join('') : '<div class="empty-state" style="grid-column:1/-1"><div class="icon">📭</div><h3>ไม่พบ id ในโฟลเดอร์ id-found</h3></div>';

  const agentRows = perAgent.map(p => {
    let status;
    if (p.error) {
      // agent เวอร์ชันเก่า/ยังไม่รองรับ list_ids → ตอบ "Unknown action"
      status = /unknown action/i.test(p.error)
        ? '<span style="color:var(--text-dim)">⚙️ ยังไม่ได้ตั้งค่าเชื่อมโฟลเดอร์</span>'
        : '<span style="color:var(--danger)">' + escHtml(p.error) + '</span>';
    } else if (p.exists === false) {
      status = '<span style="color:var(--warning)">ไม่พบโฟลเดอร์ id-found</span>';
    } else {
      status = p.total + ' id';
    }
    return `
    <div class="agent-stat">
      <span>🖥️ ${escHtml(p.name)}</span>
      <span>${status}</span>
    </div>`;
  }).join('');

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🍪 Dashboard Cookie-Run — id-found</h2>
      ${pcSelectHtml(cookieScope, 'cookieScope=this.value; openCookieDashboard()')}
      <input type="text" class="dash-search" placeholder="🔍 ค้นหาชื่อ id..." oninput="filterHeroCards(this.value)">
      <button class="btn btn-primary" onclick="openCookieDashboard()">🔄 รีเฟรช</button>
    </div>
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องทั้งหมด</div><div class="stat-val">${totalMachines}</div></div>
      <div class="stat-tile"><div class="stat-label">ออนไลน์ (ตอบกลับ)</div><div class="stat-val" style="color:var(--success)">${onlineCount}</div></div>
      <div class="stat-tile"><div class="stat-label">id ทั้งหมด</div><div class="stat-val" style="color:var(--accent)">${grandTotal}</div></div>
      <div class="stat-tile"><div class="stat-label">id ไม่ซ้ำ</div><div class="stat-val" style="color:var(--success)">${uniqueCount}</div></div>
    </div>
    <div class="id-grid">${cards}</div>
    <div id="dashNoResult" style="display:none; text-align:center; padding:36px; color:var(--text-dim)">🔍 ไม่พบชื่อที่ค้นหา</div>
    <h3 style="margin:24px 0 12px; font-size:14px; color:var(--text-secondary)">รายเครื่อง</h3>
    <div class="agent-stats">${agentRows}</div>
  `;
}

// ═══════════════════════════════════════════════════════════
//  BROADCAST → input-id / backup (ส่งไฟล์/เคลียร์ ทุกเครื่องพร้อมกัน)
//  โครงเดียวกัน ต่างแค่โฟลเดอร์ปลายทาง + เกมที่เลือกไว้ให้ตั้งต้น
// ═══════════════════════════════════════════════════════════
const BC_TARGETS = {
  input:  { subpath: 'input-id', label: 'input-id', icon: '📤',
            title: 'ส่งเข้า input-id — เลือกเกม + เครื่อง', game: 'cookie-run' },
  backup: { subpath: 'backup',   label: 'backup',   icon: '💾',
            title: 'ส่งเข้า backup — เลือกเกม + เครื่อง', game: 'main' },
  bottiket: { subpath: 'bot-tiket', label: 'bot-tiket', icon: '🎫',
            title: 'ส่งเข้า bot-tiket — ส่งครั้งแรกไปทุกเครื่อง', game: 'bot-tiket' },
};
let _bcTarget = 'input';
function bcCfg() { return BC_TARGETS[_bcTarget] || BC_TARGETS.input; }

function openBroadcastInput()  { return openBroadcastPanel('input'); }
function openBroadcastBackup() { return openBroadcastPanel('backup'); }
function openBroadcastBottiket() { return openBroadcastPanel('bottiket'); }

function openBroadcastPanel(kind) {
  _bcTarget = BC_TARGETS[kind] ? kind : 'input';
  const cfg = bcCfg();
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const n = (agentsData || []).length;
  const gameOpt = (v, txt) => `<option value="${v}"${cfg.game === v ? ' selected' : ''}>${txt}</option>`;
  document.getElementById('contentArea').innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">${cfg.icon} ${cfg.title}</h2>
      <select class="btn project-select" id="bcMode" title="โหมดการส่งไฟล์" onchange="renderBcHint()">
        <option value="broadcast">📢 ส่งเหมือนกันทุกเครื่อง</option>
        <option value="split">📦 ส่งตามลำดับ (เครื่องแรก ← ไฟล์แรก)</option>
      </select>
      <select class="btn project-select" id="bcGame" title="เลือกเกมปลายทาง (โฟลเดอร์ ${cfg.label} ของเกมนั้น)">
        ${gameOpt('pes', '⚽ PES')}
        ${gameOpt('ro', '🗡️ RO')}
        ${gameOpt('cookie-run', '🍪 Cookie-Run')}
        ${gameOpt('main', '🎮 Line Ranger')}
        ${gameOpt('bot-tiket', '🎫 bot-tiket')}
      </select>
      <button class="btn" onclick="updateSelectedAgents()" title="ดึงโค้ดใหม่จาก GitHub + รีสตาร์ท agent">⬆️ อัปเดต agent (เครื่องที่เลือก)</button>
      <button class="btn" onclick="clearTempSelected()" title="ล้างโฟลเดอร์ %TEMP% ของเครื่องที่เลือก (ไฟล์ที่กำลังใช้อยู่จะโดนข้าม)">🧹 ล้าง Temp (เครื่องที่เลือก)</button>
      <button class="btn" style="border-color:var(--danger); color:var(--danger)" onclick="clearInputAll()">🗑️ Clear ${cfg.label} (เครื่องที่เลือก)</button>
    </div>
    <div class="stat-row">
      <div class="stat-tile"><div class="stat-label">เครื่องออนไลน์</div><div class="stat-val" style="color:var(--success)">${n}</div></div>
      <div class="stat-tile"><div class="stat-label">เลือกส่ง</div><div class="stat-val" style="color:var(--accent)"><span id="bcSelCount">${n}</span> เครื่อง</div></div>
    </div>
    <div style="margin: 2px 0 14px">
      <label style="display:inline-flex; align-items:center; gap:8px; font-size:13px; font-weight:700; cursor:pointer; margin-bottom:10px">
        <input type="checkbox" id="bcAll" checked onchange="bcToggleAll(this.checked)"> เลือกทุกเครื่อง
      </label>
      <div id="bcAgents" style="display:flex; flex-wrap:wrap; gap:8px">
        ${(agentsData || []).map(a => `
          <label class="bc-chip">
            <input type="checkbox" class="bc-agent" value="${escAttr(a.agent_id)}" checked onchange="bcSyncAll()">
            🖥️ ${escHtml(a.name || a.hostname || a.agent_id)}
          </label>`).join('') || '<span style="color:var(--text-dim)">ยังไม่มีเครื่องออนไลน์</span>'}
      </div>
    </div>
    <div class="upload-zone" id="bcZone" onclick="document.getElementById('bcFile').click()">
      <div class="icon">📥</div>
      <div>ลากไฟล์มาวางที่นี่ หรือคลิกเพื่อเลือก</div>
      <small id="bcHint"></small>
    </div>
    <input type="file" id="bcFile" style="display:none" multiple>
    <h3 style="margin:20px 0 10px; font-size:14px; color:var(--text-secondary)">สถานะโหลดไฟล์รายเครื่อง</h3>
    <div id="bcProgress" style="display:grid; grid-template-columns:repeat(auto-fill,minmax(220px,1fr)); gap:6px; font-size:12px"></div>
    <h3 style="margin:20px 0 10px; font-size:14px; color:var(--text-secondary)">ผลการทำงาน</h3>
    <div id="bcLog" style="display:flex; flex-direction:column; gap:6px; font-size:13px"></div>`;

  const zone = document.getElementById('bcZone');
  const input = document.getElementById('bcFile');
  input.addEventListener('change', (e) => { broadcastFiles(e.target.files); input.value = ''; });
  zone.addEventListener('dragover', (e) => { e.preventDefault(); zone.classList.add('dragover'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('dragover'));
  zone.addEventListener('drop', (e) => {
    e.preventDefault();
    zone.classList.remove('dragover');
    broadcastFiles(e.dataTransfer.files);
  });
  bcSyncAll();
  renderBcHint();
}

function getSelectedAgents() {
  const ids = new Set(Array.from(document.querySelectorAll('.bc-agent:checked')).map(c => c.value));
  return (agentsData || []).filter(a => ids.has(a.agent_id));
}
function getBcGame() {
  const el = document.getElementById('bcGame');
  return el ? el.value : bcCfg().game;
}
function getBcMode() {
  const el = document.getElementById('bcMode');
  return el ? el.value : 'broadcast';
}
function renderBcHint() {
  const el = document.getElementById('bcHint');
  if (!el) return;
  const lb = bcCfg().label;
  el.innerHTML = getBcMode() === 'split'
    ? `โหมด <b>ส่งตามลำดับ</b> — ลากไฟล์ทั้งหมดครั้งเดียว ระบบเรียงเครื่องตามเลข + เรียงไฟล์ แล้วส่ง <b>ไฟล์แรก→เครื่องแรก, ไฟล์ที่สอง→เครื่องที่สอง</b> ไปเรื่อย ๆ เข้า <b>${lb}</b> — สูงสุด __MAX_UPLOAD_MB__MB/ไฟล์`
    : `โหมด <b>ส่งเหมือนกัน</b> — ทุกเครื่องที่เลือกได้ไฟล์ชุดเดียวกันครบ (เข้า <b>${lb}</b>) — สูงสุด __MAX_UPLOAD_MB__MB/ไฟล์`;
}
function bcToggleAll(checked) {
  document.querySelectorAll('.bc-agent').forEach(c => { c.checked = checked; });
  bcUpdateCount();
}
function bcSyncAll() {
  const all = document.querySelectorAll('.bc-agent').length;
  const checked = document.querySelectorAll('.bc-agent:checked').length;
  const master = document.getElementById('bcAll');
  if (master) master.checked = all > 0 && checked === all;
  bcUpdateCount();
}
function bcUpdateCount() {
  const el = document.getElementById('bcSelCount');
  if (el) el.textContent = document.querySelectorAll('.bc-agent:checked').length;
}

function bcLog(html, danger) {
  const el = document.getElementById('bcLog');
  if (!el) return;
  const row = document.createElement('div');
  row.style.cssText = 'padding:8px 12px; background:var(--bg-card); border:1px solid var(--border); border-radius:8px' + (danger ? '; color:var(--danger)' : '');
  row.innerHTML = html;
  el.insertBefore(row, el.firstChild);
}

// แถบ % รายเครื่อง: state = 'run' | 'ok' | 'err'
function bcProgress(agentId, mname, fname, pct, state, note) {
  const box = document.getElementById('bcProgress');
  if (!box) return;
  const key = 'bcp_' + String(agentId).replace(/[^\w-]/g, '_');
  let row = document.getElementById(key);
  if (!row) {
    row = document.createElement('div');
    row.id = key;
    row.style.cssText = 'padding:8px 10px; background:var(--bg-card); border:1px solid var(--border); border-radius:8px';
    box.appendChild(row);
  }
  const color = state === 'ok' ? 'var(--success)' : state === 'err' ? 'var(--danger)' : 'var(--accent)';
  const p = Math.max(0, Math.min(100, Math.round(pct)));
  row.title = note || '';
  row.innerHTML = '<div style="display:flex; justify-content:space-between; gap:6px"><b>🖥️ ' + escHtml(mname) + '</b>'
    + '<span style="color:' + color + '">' + (state === 'err' ? '❌' : p + '%') + '</span></div>'
    + '<div style="color:var(--text-dim); overflow:hidden; text-overflow:ellipsis; white-space:nowrap">' + escHtml(fname) + (note ? ' — ' + escHtml(note) : '') + '</div>'
    + '<div style="height:6px; background:var(--border); border-radius:3px; margin-top:4px; overflow:hidden">'
    + '<div style="height:100%; width:' + (state === 'err' ? 100 : p) + '%; background:' + color + '"></div></div>';
}

function readAsBase64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = (e) => resolve(e.target.result.split(',')[1]);
    r.onerror = () => reject(new Error('read error'));
    r.readAsDataURL(file);
  });
}

// อัปโหลด 1 ไฟล์ไปเครื่องเดียว โดยให้ agent วางในโฟลเดอร์ <game>/<subpath> เอง (base_match+subpath)
// subpath = input-id หรือ backup ตามปุ่มที่เปิดหน้ามา
// ไม่มี timeout — ไฟล์ใหญ่แค่ไหนก็รอจนจบ เลิกเองเฉพาะตอนเครื่องปลายทางหลุดออฟไลน์จริงๆ
function uploadToInput(agentId, filename, size, base64, game, subpath, onProgress) {
  return new Promise((resolve, reject) => {
    const uploadId = 'bc_' + Math.random().toString(36).substr(2, 9);
    const CHUNK = 512 * 1024;
    const total = Math.ceil(base64.length / CHUNK) || 1;
    let done = false;
    let progEvt = null;
    const onProg = (p) => { if (onProgress && size) onProgress(Math.min(99, p.received / size * 100)); };
    const cleanup = () => {
      socket.off('upload_ready', onReady); clearInterval(watch);
      if (progEvt) socket.off(progEvt, onProg);
    };
    // เฝ้าดูว่าเครื่องปลายทางยังออนไลน์ไหม — ถ้าหลุดไปเลยค่อยเลิกรอ (ไม่ใช่การจับเวลา)
    const watch = setInterval(() => {
      if (done) return;
      if (!(agentsData || []).some(a => a.agent_id === agentId)) {
        cleanup();
        reject(new Error('เครื่องปลายทางหลุดออฟไลน์'));
      }
    }, 10000);

    async function onReady(info) {
      if (info.upload_id !== uploadId) return;
      socket.off('upload_ready', onReady);
      const rid = info.request_id;
      const onResp = (resp) => {
        socket.off('response_' + rid, onResp);
        done = true; cleanup();
        if (resp.error) reject(new Error(resp.error)); else resolve(resp);
      };
      socket.on('response_' + rid, onResp);
      progEvt = 'upload_progress_' + rid;
      socket.on(progEvt, onProg);
      for (let i = 0; i < total; i++) {
        socket.emit('request_upload_chunk', {
          agent_id: agentId, request_id: rid,
          data: base64.slice(i * CHUNK, (i + 1) * CHUNK),
          is_last: (i === total - 1),
        });
        // ยิงรวดเดียวทุกก้อนจะอัดคิว socket จนตัน — เว้นจังหวะให้มันส่งออกไปก่อน
        if (i % 4 === 3) await _sleep(0);
      }
    }
    socket.on('upload_ready', onReady);
    socket.emit('request_upload_start', {
      agent_id: agentId, upload_id: uploadId,
      filename: filename, file_size: size, dest_path: filename,
      base_match: game, subpath: subpath || bcCfg().subpath,
    });
  });
}

// อัปโหลดพร้อมลองใหม่ 1 ครั้ง (ไฟล์ใหญ่เจอสะดุดครั้งเดียวไม่ควรถือว่าเจ๊ง)
async function uploadWithRetry(agentId, file, b64, game, subpath, onRetry, mname) {
  const label = mname || agentId;
  const prog = (pct) => bcProgress(agentId, label, file.name, pct, 'run');
  prog(0);
  try {
    let r;
    try {
      r = await uploadToInput(agentId, file.name, file.size, b64, game, subpath, prog);
    } catch (e) {
      if (onRetry) onRetry(e);
      bcProgress(agentId, label, file.name, 0, 'run', 'ลองใหม่');
      await _sleep(2000);
      r = await uploadToInput(agentId, file.name, file.size, b64, game, subpath, prog);
    }
    bcProgress(agentId, label, file.name, 100, 'ok');
    return r;
  } catch (e) {
    bcProgress(agentId, label, file.name, 0, 'err', String(e.message || e));
    throw e;
  }
}

async function broadcastFiles(fileList) {
  const files = Array.from(fileList || []);
  const agents = getSelectedAgents();
  const game = getBcGame();
  if (!agents.length) { toast('ยังไม่ได้เลือกเครื่อง (ติ๊กเครื่องที่จะส่งก่อน)', 'error'); return; }
  if (!files.length) return;

  if (getBcMode() === 'split') { return distributeFiles(files, agents, game); }

  for (const file of files) {
    if (file.size > __MAX_UPLOAD_MB__ * 1024 * 1024) {
      toast(file.name + ' ใหญ่เกิน __MAX_UPLOAD_MB__MB', 'error');
      continue;
    }
    let base64;
    try { base64 = await readAsBase64(file); }
    catch (e) { bcLog('❌ อ่านไฟล์ ' + escHtml(file.name) + ' ไม่ได้', true); continue; }

    let ok = 0; const fails = [];
    const mb = file.size / 1048576;
    const conc = mb > 20 ? 1 : (mb > 5 ? 2 : 4);      // ไฟล์ใหญ่ส่งทีละเครื่อง กัน socket ตัน
    if (mb > 5) bcLog(`⚙️ ${escHtml(file.name)} ${mb.toFixed(1)} MB → ส่งพร้อมกันทีละ ${conc} เครื่อง`, false);
    await runLimited(agents, conc, async (a) => {
      const mname = a.name || a.hostname || a.agent_id;
      try { await uploadWithRetry(a.agent_id, file, base64, game, null, null, mname); ok++; }
      catch (e) { fails.push(mname + ': ' + (e.message || e)); }
    });
    const failHtml = fails.length ? ' <span style="color:var(--danger)">❌ ' + fails.length + '</span>' : '';
    bcLog(`📎 <b>${escHtml(file.name)}</b> → [${escHtml(game)}] ✅ ส่งเข้า ${escHtml(bcCfg().label)} สำเร็จ ${ok}/${agents.length} เครื่อง${failHtml}` +
          (fails.length ? '<br><small style="color:var(--text-dim)">' + escHtml(fails.join(' | ')) + '</small>' : ''), false);
    toast(`ส่ง ${file.name} → ${ok}/${agents.length} เครื่อง`, fails.length ? 'error' : 'success');
  }
}

// รันงานทีละ limit ตัวพร้อมกัน (กันยิงอัปโหลดทั้งหมดพร้อมกันจน server ท่วม → chunk มาก่อน session)
async function runLimited(items, limit, fn) {
  const arr = [...items];
  let idx = 0;
  async function worker() {
    while (idx < arr.length) {
      const i = idx++;
      await fn(arr[i], i);
    }
  }
  const workers = [];
  for (let w = 0; w < Math.min(limit, arr.length); w++) workers.push(worker());
  await Promise.all(workers);
}

function _numIn(s) { const m = String(s).match(/(\d+)/); return m === null ? Number.MAX_SAFE_INTEGER : parseInt(m[1], 10); }

// โหมดส่งตามลำดับ: เรียงเครื่องตามเลข + เรียงไฟล์ แล้วส่งไฟล์ที่ i ให้เครื่องที่ i (ไม่อิงเลขตรง)
async function distributeFiles(files, agents, game) {
  const valid = files.filter(f => {
    if (f.size > __MAX_UPLOAD_MB__ * 1024 * 1024) { toast(f.name + ' ใหญ่เกิน __MAX_UPLOAD_MB__MB', 'error'); return false; }
    return true;
  });
  if (!valid.length) return;

  // เรียงไฟล์ตามเลขในชื่อ (output1..output14, ไม่มีเลขไปท้าย) + เรียงเครื่องตามเลข
  const sortedFiles = [...valid].sort((a, b) => _numIn(a.name) - _numIn(b.name) || a.name.localeCompare(b.name));
  const sortedAgents = sortAgents(agents);
  const pairN = Math.min(sortedFiles.length, sortedAgents.length);

  bcLog(`📦 ส่งตามลำดับ: ${sortedFiles.length} ไฟล์ → ${sortedAgents.length} เครื่อง (จับคู่ ${pairN})`, false);

  let assigned = 0;
  const pairs = sortedAgents.slice(0, pairN).map((a, i) => ({ a, file: sortedFiles[i] }));
  // ไฟล์ใหญ่ห้ามยิงพร้อมกันหลายตัว — ทุกเครื่องใช้ socket เส้นเดียวกัน แย่งกันจนช้าแล้ว timeout ยกแผง
  const avgMB = pairs.reduce((s, p) => s + p.file.size, 0) / Math.max(1, pairs.length) / 1048576;
  const conc = avgMB > 20 ? 1 : (avgMB > 5 ? 2 : 4);
  bcLog(`⚙️ ไฟล์เฉลี่ย ${avgMB.toFixed(1)} MB → ส่งพร้อมกันทีละ ${conc} เครื่อง`, false);
  await runLimited(pairs, conc, async ({ a, file }) => {
    const mname = a.name || a.hostname || a.agent_id;
    try {
      const b64 = await readAsBase64(file);
      const t0 = Date.now();
      bcLog(`⏫ <b>${escHtml(mname)}</b> ← ${escHtml(file.name)} (${(file.size / 1048576).toFixed(1)} MB) กำลังส่ง...`, false);
      await uploadWithRetry(a.agent_id, file, b64, game, null,
        () => bcLog(`🔁 <b>${escHtml(mname)}</b> ← ${escHtml(file.name)} สะดุด กำลังลองใหม่...`, false), mname);
      assigned++;
      const secs = Math.round((Date.now() - t0) / 1000);
      bcLog(`🎯 <b>${escHtml(mname)}</b> ← <b>${escHtml(file.name)}</b> [${escHtml(game)}] ✅ <small style="color:var(--text-dim)">${secs} วิ</small>`, false);
    } catch (e) {
      bcLog(`❌ <b>${escHtml(mname)}</b> ← ${escHtml(file.name)} (${(file.size / 1048576).toFixed(1)} MB) → ${escHtml(String(e.message || e))}`, true);
    }
  });

  // เหลือ (ไฟล์เกิน หรือ เครื่องเกิน)
  const leftFiles = sortedFiles.slice(pairN);
  const leftAgents = sortedAgents.slice(pairN);
  if (leftFiles.length) bcLog(`⚠️ ไฟล์เกิน ไม่ได้ส่ง ${leftFiles.length}: <small style="color:var(--text-dim)">${escHtml(leftFiles.map(f => f.name).join(', '))}</small>`, false);
  if (leftAgents.length) bcLog(`➖ เครื่องเกิน ไม่ได้รับไฟล์ ${leftAgents.length}: <small style="color:var(--text-dim)">${escHtml(leftAgents.map(a => a.name || a.hostname || a.agent_id).join(', '))}</small>`, false);
  toast(`ส่งตามลำดับเสร็จ: ${assigned} คู่${leftFiles.length ? ' / เหลือ ' + leftFiles.length + ' ไฟล์' : ''}`, 'success');
}

// รอผลจากเครื่องลูกแบบ "ไม่จับเวลา" — เลิกรอเฉพาะตอนเครื่องนั้นหลุดออฟไลน์จริงๆ
// (ลบไฟล์เป็นหมื่นรายการ/อ่านโฟลเดอร์ใหญ่ ใช้เวลานานกว่า timeout เดิมมาก จนขึ้น timeout ทั้งที่ยังทำงานอยู่)
function agentCall(agentId, event, payload) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (fn, v) => { if (!settled) { settled = true; clearInterval(watch); fn(v); } };
    const watch = setInterval(() => {
      if (!settled && !(agentsData || []).some(a => a.agent_id === agentId)) {
        finish(reject, new Error('เครื่องปลายทางหลุดออฟไลน์'));
      }
    }, 10000);
    socket.once('request_sent', (data) => {
      const rid = data.request_id;
      socket.once('response_' + rid, (resp) => {
        if (resp && resp.error) finish(reject, new Error(resp.error));
        else finish(resolve, resp || {});
      });
    });
    socket.emit(event, Object.assign({ agent_id: agentId }, payload || {}));
  });
}

// ถาม path จริงของไฟล์ใน <game>/<subpath> (ใช้ list_ids ที่คืน entries = full path)
function listInputEntries(agentId, game, subpath) {
  return agentCall(agentId, 'request_list_ids',
                   { subpath: subpath || bcCfg().subpath, base_match: game });
}

// ลบหลายไฟล์ด้วยกลไก "ลบปกติ" เดียวกับ file browser (request_delete_many)
function deleteManyOnAgent(agentId, paths) {
  return agentCall(agentId, 'request_delete_many', { paths: paths });
}

// 🧹 ล้าง %TEMP% ของเครื่องที่ติ๊ก — ไฟล์ที่กำลังใช้อยู่จะโดนข้าม (จับ exception เงียบ)
async function clearTempSelected() {
  const agents = getSelectedAgents();
  if (!agents.length) { toast('ยังไม่ได้เลือกเครื่อง (ติ๊กเครื่องก่อน)', 'error'); return; }
  if (!confirm(`🧹 ล้างโฟลเดอร์ %TEMP% ของ ${agents.length} เครื่องที่เลือก ?\n\n`
    + `ไฟล์ที่กำลังถูกใช้งานอยู่จะโดนข้าม (ลบไม่ได้) · ปลอดภัยกับ agent — ของที่ agent ใช้ก็จะโดนข้ามเช่นกัน`)) return;

  let okN = 0, failN = 0, totFiles = 0, totDirs = 0, totBytes = 0;
  await Promise.all(agents.map(async (a) => {
    const mname = a.name || a.hostname || a.agent_id;
    const r = await mcReq(a.agent_id, 'request_clear_temp', {}, 300000);
    if (r && r.success) {
      okN++;
      totFiles += (r.deleted_files || 0);
      totDirs  += (r.deleted_dirs  || 0);
      totBytes += (r.freed_bytes   || 0);
      bcLog(`🧹 <b>${escHtml(mname)}</b> → ลบไฟล์ ${r.deleted_files || 0} / โฟลเดอร์ ${r.deleted_dirs || 0}`
            + (r.failed ? ` <span style="color:var(--warning)">(ข้าม ${r.failed})</span>` : '')
            + ` · คืนเนื้อที่ ${Math.round((r.freed_bytes || 0) / (1024 * 1024))} MB`
            + ` · ว่าง ${r.free_mb_after || 0} MB`, false);
    } else {
      failN++;
      let msg = (r && r.error) || 'ไม่ตอบ';
      if (/unknown action/i.test(msg)) msg = 'agent เวอร์ชันเก่า — กด "⬆️ อัปเดต agent (เครื่องที่เลือก)" ก่อน';
      bcLog(`❌ <b>${escHtml(mname)}</b> → ${escHtml(msg)}`, true);
    }
  }));
  toast(`ล้าง Temp เสร็จ: ${okN}/${agents.length} เครื่อง · ลบไฟล์รวม ${totFiles.toLocaleString()} `
        + `· คืน ${Math.round(totBytes / (1024 * 1024)).toLocaleString()} MB`,
        failN ? 'warning' : 'success');
}

async function clearInputAll() {
  const agents = getSelectedAgents();
  const game = getBcGame();
  const cfg = bcCfg();
  if (!agents.length) { toast('ยังไม่ได้เลือกเครื่อง (ติ๊กเครื่องก่อน)', 'error'); return; }
  if (!confirm(`⚠️ ลบข้อมูลทั้งหมดในโฟลเดอร์ ${game}\\${cfg.subpath} ของเครื่องที่เลือก (${agents.length} เครื่อง) ?\n\nการลบนี้กู้คืนไม่ได้`)) return;

  // ทำทีละเครื่อง: ถาม path จริง → ลบด้วย request_delete_many (ตัวลบปกติ)
  let okMachines = 0, totalDeleted = 0;
  for (const a of agents) {
    const mname = a.name || a.hostname || a.agent_id;
    try {
      bcLog(`🔎 <b>${escHtml(mname)}</b> → กำลังอ่านรายการไฟล์...`, false);
      const info = await listInputEntries(a.agent_id, game, cfg.subpath);
      if (info.exists === false) {
        bcLog(`🗑️ <b>${escHtml(mname)}</b> → <span style="color:var(--warning)">ไม่พบโฟลเดอร์ ${escHtml(cfg.label)}</span>`, false);
        continue;
      }
      const paths = info.entries || [];
      if (!paths.length) {
        okMachines++;
        bcLog(`🗑️ <b>${escHtml(mname)}</b> → ว่างอยู่แล้ว (0 รายการ)`, false);
        continue;
      }
      bcLog(`🗑️ <b>${escHtml(mname)}</b> → กำลังลบ ${paths.length.toLocaleString()} รายการ...`, false);
      const res = await deleteManyOnAgent(a.agent_id, paths);
      okMachines++; totalDeleted += (res.deleted || 0);
      bcLog(`🗑️ <b>${escHtml(mname)}</b> → ลบ ${res.deleted || 0} รายการ` +
            (res.failed ? ` <span style="color:var(--warning)">(พลาด ${res.failed})</span>` : ''), false);
    } catch (e) {
      bcLog(`❌ <b>${escHtml(mname)}</b> → ${escHtml(String(e.message || e))}`, true);
    }
  }
  toast(`เคลียร์ ${cfg.label} เสร็จ: ${okMachines}/${agents.length} เครื่อง (ลบรวม ${totalDeleted})`, 'success');
}

// ═══════════════════════════════════════════════════════════
//  BOT UPDATE — ติ๊กเลือกเฉพาะเครื่องที่ต้องการอัปเดต
//  เครื่องที่ไม่ติ๊ก = ไม่โดนแตะเลย (กันเครื่องที่ตั้งค่า/ใช้ฟังก์ชันคนละแบบโดนทับ)
// ═══════════════════════════════════════════════════════════
let _buAgents = [];

// เนื้อไฟล์ force-update.bat ที่จะส่งให้เครื่องที่ยังไม่มี (ASCII ล้วน กัน cmd อ่านภาษาไทยเพี้ยน)
const BU_FORCE_BAT = [
  '@echo off',
  'title FORCE UPDATE - PES Bot',
  'cd /d "%~dp0"',
  'echo [1/3] Closing PES bot only (agent.py is NOT touched) ...',
  "powershell -NoProfile -Command \"Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*login.py*' -or $_.CommandLine -like '*auto_update.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }\" >nul 2>&1",
  'timeout /t 2 /nobreak >nul',
  'echo [2/3] Running silent update ...',
  'py auto_update.py --silent --force --no-relaunch',
  'echo [3/3] Making sure the bot is running ...',
  'timeout /t 15 /nobreak >nul',
  "powershell -NoProfile -Command \"if (Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -like '*login.py*' }) { exit 0 } else { exit 1 }\"",
  'if errorlevel 1 start "" login.bat',
  'echo [4/4] Making sure the remote agent is alive ...',
  "powershell -NoProfile -Command \"if (-not (Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -like '*agent.py*' })) { $a = Get-ChildItem -Path C:\\Users\\*\\Downloads\\remote\\remote-file\\agent.py,C:\\remote-file\\agent.py,D:\\remote-file\\agent.py -ErrorAction SilentlyContinue | Select-Object -First 1; if ($a) { Start-Process pythonw -ArgumentList $a.FullName -WorkingDirectory $a.DirectoryName } }\" >nul 2>&1",
  'exit',
  ''
].join('\r\n');

// ส่ง force-update.bat ไปวางในโฟลเดอร์โปรเจกต์ของเครื่องนั้น (subpath '.' = โฟลเดอร์หลัก)
async function buSendBat(agentId, base) {
  const b64 = btoa(BU_FORCE_BAT);
  return uploadToInput(agentId, 'force-update.bat', BU_FORCE_BAT.length, b64, base, '.');
}

// ── โหมดของหน้า "อัปเดตบอท": 'bot' = force-update.bat (pes) · 'lgr' = autoupdate-lg.bat (Line Ranger จาก GitHub)
//    แต่ละโหมดจำค่าที่ตั้งแยกกันใน localStorage จะได้ไม่ทับกัน
let _buMode = 'bot';
const BU_MODES = {
  bot: { key: 'botUpdateCfg',    base: 'pes',  name: 'force-update.bat',  title: '⬆️ อัปเดตบอท — ติ๊กเลือกเฉพาะเครื่องที่ต้องการ' },
  lgr: { key: 'botUpdateCfgLgr', base: 'main', name: 'autoupdate-lg.bat', title: '🏹 อัปเดต LGR (Line Ranger) จาก GitHub — ติ๊กเลือกเฉพาะเครื่องที่ต้องการ' },
};

// เนื้อไฟล์ autoupdate-lg.bat ที่เว็บส่งไปทับในโฟลเดอร์ main ของเครื่องลูก "ทุกครั้ง" ก่อนรัน (ASCII ล้วน)
//   ต่างจาก autoupdate-lg.bat ตัวเดิมบน Desktop ของ pc_1 ตรงที่:
//   - อัปเดต "โฟลเดอร์ที่ไฟล์นี้อยู่" (%~dp0) แทน .\main — run_file รันไฟล์โดย cwd = โฟลเดอร์โปรเจกต์
//     ตัวเดิมจะไปสร้าง main\main ซ้อน
//   - ไม่ taskkill python.exe ทั้งเครื่อง (จะฆ่า agent/server/บอทเกมอื่นไปด้วย) — ให้ agent หยุดเฉพาะบอทใน
//     โฟลเดอร์ main ผ่านคำสั่ง stop ก่อนรันแทน
//   - ไม่ pause (ไม่มีคนกดที่เครื่องลูก) และเขียนผลลง autoupdate-lg.log บรรทัดแรก (OK/ERROR) ให้เว็บอ่านกลับ
// โหลดแบบรายไฟล์: ดึงรายชื่อไฟล์จาก GitHub API → ข้าม Tesseract-OCR/logs/old/backup → เทียบ git blob sha
//   กับไฟล์ในเครื่อง โหลดเฉพาะไฟล์ที่เปลี่ยน ลง %EXTRACT_DIR%\src (เร็วกว่าโหลด zip ทั้งก้อนมาก)
//   exit 2 = เรียก API ไม่ได้ → bat ถอยไปใช้ zip แบบเดิม · exit 1 = โหลดไฟล์ไม่สำเร็จ
const BU_LGR_PS = String.raw`
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$log = $env:DOWNLOAD_LOG
$wc = New-Object Net.WebClient
$wc.Headers.Add('User-Agent', 'lgr-update')
$wc.Encoding = [Text.Encoding]::UTF8   # ชื่อไฟล์ภาษาไทย: ถ้าไม่ตั้ง จะถอด JSON ด้วย codepage เครื่อง → path เพี้ยน → 404
try { $t = $wc.DownloadString('https://api.github.com/repos/leokungYT/main/git/trees/main?recursive=1') | ConvertFrom-Json }
catch { Add-Content -Path $log -Value ('tree api: ' + $_.Exception.Message); exit 2 }
if ($t.truncated) { exit 2 }
$skip = '^(Tesseract-OCR|logs|old|backup|backup-id)/|^autoupdate-lg\.bat$'
$files = @($t.tree | Where-Object { $_.type -eq 'blob' -and $_.path -notmatch $skip -and $_.path -notmatch '[^\x20-\x7E]' })   # ข้ามไฟล์ชื่อไม่ใช่อังกฤษ (ไทย ฯลฯ)
$dst = Join-Path $env:EXTRACT_DIR 'src'
$keep = @{}
$i = 0; $got = 0
foreach ($f in $files) {
  $i++
  $p = $f.path.Replace('/', '\')
  $keep[$p.ToLower()] = 1
  if (Test-Path -LiteralPath $p -PathType Leaf) {
    $b = [IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $p).ProviderPath)
    $h = [Text.Encoding]::ASCII.GetBytes('blob ' + $b.Length + [char]0)
    $sha = [Security.Cryptography.SHA1]::Create()
    [void]$sha.TransformBlock($h, 0, $h.Length, $null, 0)
    [void]$sha.TransformFinalBlock($b, 0, $b.Length)
    if ((-join ($sha.Hash | ForEach-Object { $_.ToString('x2') })) -eq $f.sha) { continue }
  }
  $o = Join-Path $dst $p
  [void](New-Item -ItemType Directory -Force -Path (Split-Path $o))
  $url = 'https://raw.githubusercontent.com/leokungYT/main/main/' + (($f.path.Split('/') | ForEach-Object { [Uri]::EscapeDataString($_) }) -join '/')
  Write-Host ('  [' + $i + '/' + $files.Count + '] ' + $f.path)
  $ok = $false
  for ($r = 0; $r -lt 3 -and -not $ok; $r++) {
    try { $wc.DownloadFile($url, $o); $ok = $true } catch { Start-Sleep 2; $err = $_.Exception.Message }
  }
  if (-not $ok) { Add-Content -Path $log -Value ($f.path + ': ' + $err); exit 1 }
  $got++
}
if (Test-Path img) {
  $root = (Get-Location).Path.TrimEnd('\') + '\'
  Get-ChildItem img -Recurse -File | Where-Object { -not $keep[$_.FullName.Substring($root.Length).ToLower()] } | Remove-Item -Force
}
Write-Host ('  changed files: ' + $got)
exit 0
`;
function _psEncoded(s) {
  let bin = '';
  for (let i = 0; i < s.length; i++) { const c = s.charCodeAt(i); bin += String.fromCharCode(c & 255, c >> 8); }
  return btoa(bin);
}

const BU_LGR_BAT = [
  '@echo off',
  'title AUTO UPDATE - Line Ranger (LGR) from GitHub',
  'cd /d "%~dp0"',
  'set "REPO_URL=https://github.com/leokungYT/main/archive/refs/heads/main.zip"',
  'set "ZIP_NAME=main_update.zip"',
  'set "EXTRACT_DIR=update_temp"',
  'set "LOG=%~dp0autoupdate-lg.log"',
  'set "DOWNLOAD_LOG=%~dp0autoupdate-lg-download.log"',
  '> "%LOG%" echo RUNNING %date% %time%',
  'type nul > "%DOWNLOAD_LOG%"',
  'echo [1/5] Stopping adb (file locks) ...',
  'taskkill /f /im adb.exe >nul 2>&1',
  'if exist "%ZIP_NAME%" del /q "%ZIP_NAME%"',
  'if exist "%EXTRACT_DIR%" rd /s /q "%EXTRACT_DIR%"',
  'echo [2/5] Downloading changed files from GitHub (skip Tesseract-OCR) ...',
  'mkdir "%EXTRACT_DIR%\\src" >nul 2>&1',
  'powershell -NoProfile -ExecutionPolicy Bypass -EncodedCommand ' + _psEncoded(BU_LGR_PS),
  'if errorlevel 2 goto zipdl',
  'if errorlevel 1 goto dlfail',
  'set "SRC=%EXTRACT_DIR%\\src"',
  'dir /s /b /a-d "%SRC%" >nul 2>&1 || goto cleanup',
  'goto copy',
  ':zipdl',
  'echo [2/5] File list unavailable - downloading full zip ...',
  'curl -k -f -L --retry 3 --retry-delay 3 --connect-timeout 15 --speed-limit 1024 --speed-time 60 "%REPO_URL%" -o "%ZIP_NAME%.curl" >nul 2>>"%DOWNLOAD_LOG%"',
  'if errorlevel 1 del /q "%ZIP_NAME%.curl" >nul 2>&1',
  'if exist "%ZIP_NAME%.curl" move /y "%ZIP_NAME%.curl" "%ZIP_NAME%" >nul',
  "if not exist \"%ZIP_NAME%\" powershell -NoProfile -Command \"[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -Uri '%REPO_URL%' -OutFile '%ZIP_NAME%' -UseBasicParsing -TimeoutSec 60 } catch { $_.Exception.Message | Add-Content -Path '%DOWNLOAD_LOG%'; exit 1 }\" >nul 2>&1",
  'if not exist "%ZIP_NAME%" goto dlfail',
  'echo [3/5] Extracting ...',
  "powershell -NoProfile -Command \"Expand-Archive -Path '%ZIP_NAME%' -DestinationPath '%EXTRACT_DIR%' -Force\" >nul 2>&1",
  'set "SRC="',
  'for /d %%f in ("%EXTRACT_DIR%\\*") do set "SRC=%%f"',
  'if not defined SRC goto exfail',
  'if exist "%SRC%\\backup" rd /s /q "%SRC%\\backup"',
  'if exist "%SRC%\\backup-id" rd /s /q "%SRC%\\backup-id"',
  'if exist "%SRC%\\Tesseract-OCR" rd /s /q "%SRC%\\Tesseract-OCR"',
  'if exist "%SRC%\\autoupdate-lg.bat" del /q "%SRC%\\autoupdate-lg.bat"',
  'if exist "img" rd /s /q "img"',
  ':copy',
  'echo [4/5] Copying new files over this folder (backup / backup-id are kept) ...',
  'xcopy /s /e /y /c "%SRC%\\*" "%~dp0." >nul',
  'if errorlevel 1 goto cpfail',
  'rem --- CRITICAL: GitHub zip is LF - cmd.exe cannot parse LF .bat -> silent exit ---',
  'rem --- Convert all .bat/.cmd to CRLF (byte-safe, preserves UTF-8 Thai) ---',
  'powershell -NoProfile -Command "Get-ChildItem \'%~dp0.\' -Recurse -Include *.bat,*.cmd -ErrorAction SilentlyContinue | Where-Object { $_.FullName -notmatch \'\\\\.git\\\\\' } | ForEach-Object { try { $b = [System.IO.File]::ReadAllBytes($_.FullName); $needs = $false; for ($i=0; $i -lt [Math]::Min(500,$b.Length); $i++) { if ($b[$i] -eq 0x0A -and ($i -eq 0 -or $b[$i-1] -ne 0x0D)) { $needs = $true; break } }; if ($needs) { $out = New-Object System.Collections.Generic.List[byte]; for ($i=0; $i -lt $b.Length; $i++) { if ($b[$i] -eq 0x0A -and ($i -eq 0 -or $b[$i-1] -ne 0x0D)) { $out.Add(0x0D); $out.Add(0x0A) } else { $out.Add($b[$i]) } }; [System.IO.File]::WriteAllBytes($_.FullName, $out.ToArray()) } } catch {} }" >nul 2>&1',
  ':cleanup',
  'echo [5/5] Cleaning up ...',
  'del /q "%ZIP_NAME%" >nul 2>&1',
  'rd /s /q "%EXTRACT_DIR%" >nul 2>&1',
  'rem --- auto-sync to Desktop\\pes and Desktop\\main (non-git copies) ---',
  'for %%D in ("%USERPROFILE%\\Desktop\\pes" "%USERPROFILE%\\Desktop\\main") do (',
  '  if exist "%%~D" if /I not "%%~fD"=="%~dp0." (',
  '    echo [SYNC] -^> %%~D',
  '    robocopy "%~dp0." "%%~D" *.py *.bat /E /XD backup backup-id input-id logs login-success login-failed wg api .git __pycache__ old Tesseract-OCR /XF configmain.json evpn_creds.txt creds.json ranger-gear_config.json /NJH /NJS /NP /R:2 /W:1 >nul',
  '    if exist "%~dp0swap_bot" (',
  '      if not exist "%%~D\\swap_bot" mkdir "%%~D\\swap_bot"',
  '      robocopy "%~dp0swap_bot" "%%~D\\swap_bot" *.py /NJH /NJS /NP /R:2 /W:1 >nul',
  '    )',
  '  )',
  ')',
  '> "%LOG%" echo OK updated %date% %time%',
  'echo Update Successful',
  'exit /b 0',
  ':dlfail',
  '> "%LOG%" echo ERROR download failed; see autoupdate-lg-download.log for details',
  "powershell -NoProfile -Command \"$d = (Get-Content -LiteralPath '%DOWNLOAD_LOG%' -Raw) -replace '\\s+', ' '; if ($d.Length -gt 300) { $d = $d.Substring(0, 300) }; if (-not $d.Trim()) { $d = 'No download error details captured' }; 'ERROR download failed: ' + $d.Trim() | Set-Content -LiteralPath '%LOG%' -Encoding ASCII\" >nul 2>&1",
  'exit /b 1',
  ':exfail',
  '> "%LOG%" echo ERROR extract failed (zip corrupt or PowerShell Expand-Archive missing)',
  'del /q "%ZIP_NAME%" >nul 2>&1',
  'exit /b 1',
  ':cpfail',
  '> "%LOG%" echo ERROR copy failed (some files locked - is the bot still running?)',
  'del /q "%ZIP_NAME%" >nul 2>&1',
  'rd /s /q "%EXTRACT_DIR%" >nul 2>&1',
  'exit /b 1',
  ''
].join('\r\n');

async function buSendLgrBat(agentId, base, name) {
  const b64 = btoa(BU_LGR_BAT);
  return uploadToInput(agentId, name || 'autoupdate-lg.bat', BU_LGR_BAT.length, b64, base, '.');
}

// ส่งไฟล์อัปเดต — ตัดสินจาก base ของเครื่องนั้น ไม่ใช่ _buMode ทั้งหน้า
//   main = LGR (autoupdate-lg.bat จาก GitHub) · อย่างอื่น (pes/cookie-run/...) = force-update.bat
function buIsLgr(cfg) { return String(cfg && cfg.base || '').toLowerCase() === 'main'; }
function buSendAny(agentId, cfg) {
  return buIsLgr(cfg) ? buSendLgrBat(agentId, cfg.base, cfg.name) : buSendBat(agentId, cfg.base);
}

// path เต็มของโฟลเดอร์โปรเจกต์บนเครื่องนั้น (จาก allowed_paths ที่ agent ส่งมาตอน register)
function buBasePath(a, base) {
  const want = String(base || '').toLowerCase();
  for (const p of (a.allowed_paths || [])) {
    const s = String(p).replace(/[\\\/]+$/, '');
    const bn = s.split(/[\\\/]/).pop().toLowerCase();
    if (bn === want) return s;
  }
  return null;
}

// อ่านไฟล์ข้อความเล็กๆ จากเครื่องลูก (เช่น log ผลอัปเดต) — เข้าคิวเดียวกับ mcReq กัน request_sent สลับเครื่อง
function buReadText(agentId, path, waitMs) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v || {}); } };
    _mcChain = _mcChain.then(() => new Promise((next) => {
      let sent = false;
      const onSent = (d) => {
        sent = true;
        const rid = d.request_id;
        const chunks = [];
        const onChunk = (c) => {
          if (c.error) { socket.off('file_chunk_' + rid, onChunk); done({ error: c.error }); return; }
          chunks.push(c.data || '');
          if (c.is_last) { socket.off('file_chunk_' + rid, onChunk); done({ text: atob(chunks.join('')) }); }
        };
        socket.on('file_chunk_' + rid, onChunk);
        socket.once('response_' + rid, (resp) => {
          if (resp && resp.error) { socket.off('file_chunk_' + rid, onChunk); done({ error: resp.error }); }
        });
        setTimeout(() => { socket.off('file_chunk_' + rid, onChunk); done({ error: 'หมดเวลาอ่านไฟล์' }); }, waitMs || 20000);
        next();
      };
      socket.once('request_sent', onSent);
      setTimeout(() => {
        if (!sent) { socket.off('request_sent', onSent); done({ error: 'เครื่องไม่ออนไลน์หรือไม่ตอบ' }); next(); }
      }, 8000);
      socket.emit('request_download', { agent_id: agentId, path: path });
    }));
  });
}

// รอจนงาน (pid ของ cmd ที่รัน .bat) หายจากรายการ status ของ agent — คืน true = จบแล้ว, false = หมดเวลา
async function buWaitJob(agentId, base, pid, maxMs) {
  const t0 = Date.now();
  while (Date.now() - t0 < (maxMs || 300000)) {
    await new Promise(r => setTimeout(r, 5000));
    const st = await mcReq(agentId, 'request_run_file', { sub: 'status', base_match: base }, 15000);
    if (st.error) continue;
    if (!(st.jobs || []).some(j => j.pid === pid)) return true;
  }
  return false;
}

// อัปเดต LGR หนึ่งเครื่อง: หยุดบอทใน main → ส่ง autoupdate-lg.bat → รัน → รอจบ → อ่านผลจาก log → (เปิดบอทใหม่)
async function buUpdateOneLgr(i, quiet, cfgOverride) {
  const a = _buAgents[i];
  if (!a) return false;
  const cfg = cfgOverride || buCfgFor(i);
  const el = document.getElementById('bu_status_' + i);
  const setSt = (html) => { if (el) el.innerHTML = html; };
  const mname = a.name || a.hostname || a.agent_id;
  const S = (c, t) => '<span style="color:var(--' + c + '); font-size:12px">' + t + '</span>';
  const fail = (t) => { setSt(S('danger', '❌ ' + escHtml(t))); if (!quiet) toast(mname + ': ' + t, 'error'); return false; };

  if (cfg.stopFirst) {
    setSt(S('accent', '⏹️ หยุดบอทใน ' + escHtml(cfg.base) + ' ก่อน...'));
    const st = await mcReq(a.agent_id, 'request_run_file', { sub: 'stop', base_match: cfg.base }, 60000);
    if (st.error) return fail('หยุดบอทไม่ได้: ' + st.error);
    if (st.note) return fail(st.note);
  }

  setSt(S('accent', '📤 ส่ง ' + escHtml(cfg.name) + ' ...'));
  try {
    await buSendLgrBat(a.agent_id, cfg.base, cfg.name);
  } catch (e) {
    return fail('ส่งไฟล์ไม่สำเร็จ: ' + String(e.message || e));
  }

  setSt(S('accent', '⏳ กำลังดึงโค้ดใหม่จาก GitHub (leokungYT/main)...'));
  const run = await mcReq(a.agent_id, 'request_run_file',
    { sub: 'start', base_match: cfg.base, name: cfg.name, hidden: false, force: true }, 60000);
  if (run.error) return fail(run.error);

  const finished = await buWaitJob(a.agent_id, cfg.base, run.pid, 300000);
  const base = buBasePath(a, cfg.base);
  let verdict = null;
  if (base) {
    const r = await buReadText(a.agent_id, base + '\\autoupdate-lg.log', 20000);
    if (r && r.text) verdict = (r.text.split(/\r?\n/)[0] || '').trim();
  }
  if (!finished && (!verdict || /^RUNNING/.test(verdict))) return fail('อัปเดตนานเกิน 5 นาที ยังไม่จบ (ดูหน้าต่างที่เครื่องนั้น)');
  if (!verdict) return fail('รันแล้วแต่อ่านผลไม่ได้ (ไม่มี autoupdate-lg.log ในโฟลเดอร์ ' + cfg.base + ')');
  if (!/^OK/.test(verdict)) return fail(verdict.replace(/^ERROR\s*/, ''));

  let msg = S('success', '✅ อัปเดต LGR เสร็จ (' + escHtml(verdict.replace(/^OK updated\s*/, '')) + ')');
  setSt(msg);

  if (cfg.restart) {
    setSt(msg + ' ' + S('accent', '· ⏳ เปิด ' + escHtml(cfg.restart) + '...'));
    const rs = await mcReq(a.agent_id, 'request_run_file',
      { sub: 'start', base_match: cfg.base, name: cfg.restart, hidden: false }, 60000);
    msg += ' ' + (rs.error
      ? S('warning', '· ⚠️ เปิดบอท: ' + escHtml(rs.error))
      : S('success', '· ▶️ เปิด ' + escHtml(cfg.restart) + ' แล้ว (PID ' + escHtml(String(rs.pid || '')) + ')'));
    setSt(msg);
  }

  if (cfg.alsoAgent) {
    setSt(msg + ' ' + S('accent', '· ⏳ อัปเดต agent...'));
    try {
      await updateOneAgent(a.agent_id);
      setSt(msg + ' ' + S('success', '· ✅ agent อัปเดตแล้ว'));
    } catch (e) {
      setSt(msg + ' ' + S('warning', '· ⚠️ agent: ' + escHtml(String(e.message || e))));
    }
  }

  if (!quiet) toast(mname + ': อัปเดต LGR เสร็จ', 'success');
  return true;
}

async function buSendBatSelected() {
  const idxs = buIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง', 'error'); return; }
  // ขนาน — ไฟล์เล็ก โหลด socket ไม่หนัก
  const t0 = Date.now();
  const results = await Promise.allSettled(idxs.map(i => {
    const a = _buAgents[i];
    const cfg = buCfgFor(i);
    const el = document.getElementById('bu_status_' + i);
    if (el) el.innerHTML = '<span style="color:var(--accent); font-size:12px">⏳ กำลังส่ง ' + escHtml(cfg.name) + ' (' + escHtml(cfg.base) + ') ...</span>';
    return buSendAny(a.agent_id, cfg).then(() => {
      if (el) el.innerHTML = '<span style="color:var(--success); font-size:12px">📤 ส่ง ' + escHtml(cfg.name) + ' (' + escHtml(cfg.base) + ') แล้ว</span>';
      return true;
    }).catch(e => {
      if (el) el.innerHTML = '<span style="color:var(--danger); font-size:12px">❌ ส่งไฟล์ไม่สำเร็จ: ' + escHtml(String(e.message || e)) + '</span>';
      return false;
    });
  }));
  const ok = results.filter(r => r.status === 'fulfilled' && r.value).length;
  const dt = ((Date.now() - t0) / 1000).toFixed(1);
  toast('ส่งไฟล์เสร็จ: ' + ok + '/' + idxs.length + ' เครื่อง (' + dt + 's)', ok === idxs.length ? 'success' : 'error');
}

// ชื่อไฟล์เริ่มต้นของแต่ละโปรเจกต์ — ใช้ตอน dropdown เปลี่ยนแล้วช่อง "ไฟล์" ยังเป็นค่า default
const BU_DEFAULT_NAME = { main: 'autoupdate-lg.bat', pes: 'force-update.bat' };
const BU_ALL_DEFAULTS = Object.values(BU_DEFAULT_NAME);
function buDefaultName(base) { return BU_DEFAULT_NAME[String(base || '').toLowerCase()] || 'force-update.bat'; }

function buCfg() {
  const M = BU_MODES[_buMode] || BU_MODES.bot;
  const g = (id) => document.getElementById(id);
  const sel = g('buProject'), file = g('buFile'), also = g('buAlsoAgent'), stop = g('buStopFirst'), rs = g('buRestart');
  const name = file ? (file.value || '').trim() : '';
  const base = sel ? sel.value : M.base;
  return {
    base: base,
    name: name || buDefaultName(base) || M.name,
    alsoAgent: also ? also.checked : false,
    stopFirst: stop ? stop.checked : true,          // โหมด LGR: หยุดบอทใน main ก่อนอัปเดต
    restart: rs ? (rs.value || '').trim() : '',     // โหมด LGR: ไฟล์ที่จะเปิดหลังอัปเดต (ว่าง = ไม่เปิด)
  };
}

// cfg ของเครื่องการ์ด i: ถ้าการ์ดเลือก dropdown/ไฟล์เอง ใช้ของการ์ด ไม่งั้นใช้ของ global
function buCfgFor(i) {
  const g = buCfg();
  const psel = document.getElementById('bu_proj_' + i);
  const pfile = document.getElementById('bu_file_' + i);
  const base = psel && psel.value ? psel.value : g.base;
  const nameRaw = pfile ? (pfile.value || '').trim() : '';
  const name = nameRaw || (base === g.base ? g.name : buDefaultName(base));
  return Object.assign({}, g, { base: base, name: name });
}

// global dropdown เปลี่ยนโปรเจกต์ -> เติมชื่อไฟล์ default ของโปรเจกต์นั้นให้ (ถ้าช่องยังเป็น default ตัวอื่น)
function buOnProjectChange() {
  const sel = document.getElementById('buProject');
  const file = document.getElementById('buFile');
  if (sel && file) {
    const cur = (file.value || '').trim();
    if (!cur || BU_ALL_DEFAULTS.includes(cur)) file.value = buDefaultName(sel.value);
  }
  buSaveCfg();
}

function buSaveCfg() { try { localStorage.setItem((BU_MODES[_buMode] || BU_MODES.bot).key, JSON.stringify(buCfg())); } catch (e) {} }

// การ์ด i เปลี่ยน dropdown -> อัปเดต placeholder ของช่องไฟล์ให้เป็น default ของโปรเจกต์ใหม่
function buCardSync(i) {
  const sel = document.getElementById('bu_proj_' + i);
  const file = document.getElementById('bu_file_' + i);
  if (!sel || !file) return;
  const def = buDefaultName(sel.value);
  file.placeholder = def;
  const cur = (file.value || '').trim();
  if (cur && BU_ALL_DEFAULTS.includes(cur) && cur !== def) file.value = '';
}

function buIncluded() {
  const out = [];
  for (let i = 0; i < _buAgents.length; i++) {
    const cb = document.getElementById('bu_inc_' + i);
    if (cb && cb.checked) out.push(i);
  }
  return out;
}

function buTickAll(v) {
  document.querySelectorAll('.bu_inc').forEach(cb => { cb.checked = !!v; });
  buCount();
}

function buCount() {
  const el = document.getElementById('buCount');
  if (el) el.textContent = 'ติ๊กไว้ ' + buIncluded().length + ' / ' + _buAgents.length + ' เครื่อง';
}

function openBotUpdateDashboard(mode) {
  _buMode = (mode === 'lgr') ? 'lgr' : 'bot';
  const M = BU_MODES[_buMode];
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  const content = document.getElementById('contentArea');
  _buAgents = (agentsData || []).slice();
  if (!_buAgents.length) {
    content.innerHTML = '<div class="empty-state"><div class="icon">🖥️</div><h3>ยังไม่มีเครื่องลูกออนไลน์</h3></div>';
    return;
  }

  let cfg = { base: M.base, name: M.name, alsoAgent: false, stopFirst: true, restart: '' };
  try { cfg = Object.assign(cfg, JSON.parse(localStorage.getItem(M.key) || '{}')); } catch (e) {}

  const inputStyle = 'background:var(--bg-card); border:1px solid var(--border); color:var(--text-primary); border-radius:8px; padding:8px 10px';
  const projOpts = RUN_PROJECTS.map(p =>
    '<option value="' + escAttr(p.key) + '"' + (cfg.base === p.key ? ' selected' : '') + '>' + escHtml(p.label) + '</option>').join('');

  // ค่าเริ่มต้น "ไม่ติ๊ก" ทุกเครื่อง — ต้องเลือกเองก่อนถึงจะโดนอัปเดต (กันเผลอทับทั้งฟลีต)
  // แต่ละการ์ดมี dropdown + ช่องไฟล์ของตัวเอง -> override ได้รายเครื่อง (เครื่องนี้อัป pes, อีกเครื่องอัป main)
  const cardSelectStyle = 'background:var(--bg-card); border:1px solid var(--border); color:var(--text-primary); border-radius:6px; padding:4px 8px; font-size:12px';
  const cardFileStyle = 'background:var(--bg-card); border:1px solid var(--border); color:var(--text-primary); border-radius:6px; padding:4px 8px; font-size:12px; width:180px';
  const cardProjOpts = (sel) => RUN_PROJECTS.map(p =>
    '<option value="' + escAttr(p.key) + '"' + (sel === p.key ? ' selected' : '') + '>' + escHtml(p.label) + '</option>').join('');
  const cards = _buAgents.map((a, i) => {
    const label = escHtml(a.name || a.hostname || a.agent_id);
    return '<div class="mumu-card" id="bu_card_' + i + '">' +
      '<div class="mumu-head">' +
        '<label style="display:flex; align-items:center; gap:8px; cursor:pointer; font-weight:700; font-size:14px">' +
          '<input type="checkbox" class="bu_inc" id="bu_inc_' + i + '" style="width:auto; margin:0" onchange="buCount()">' +
          '<span>🖥️ ' + label + '</span>' +
        '</label>' +
        '<div class="mumu-actions">' +
          '<button class="btn btn-primary" onclick="buUpdateOne(' + i + ')">⬆️ อัปเดตเครื่องนี้</button>' +
        '</div>' +
      '</div>' +
      '<div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center; padding:6px 10px 0">' +
        '<select id="bu_proj_' + i + '" style="' + cardSelectStyle + '" onchange="buCardSync(' + i + ')" title="โปรเจกต์ที่จะอัปเดตบนเครื่องนี้">' + cardProjOpts(cfg.base) + '</select>' +
        '<input type="text" id="bu_file_' + i + '" style="' + cardFileStyle + '" placeholder="' + escAttr(cfg.name) + '" title="ไฟล์ .bat ที่จะรันบนเครื่องนี้ (ว่าง = ตาม default ของโปรเจกต์)">' +
      '</div>' +
      '<div class="mumu-body" id="bu_status_' + i + '"><span style="color:var(--text-dim); font-size:12px">— ยังไม่ได้สั่งอัปเดต</span></div>' +
    '</div>';
  }).join('');

  content.innerHTML =
    '<div class="toolbar">' +
      '<h2 style="flex:1; font-size:18px">' + M.title + '</h2>' +
      '<button class="btn btn-primary" onclick="openBotUpdateDashboard(\'' + _buMode + '\')">🔄 รีเฟรช</button>' +
    '</div>' +
    '<div class="pick-panel" style="margin-bottom:14px">' +
      '<div class="pick-head">' +
        '<span class="pick-title">⚙️ เลือกโปรเจกต์ + ไฟล์อัปเดตที่จะสั่งรันบนเครื่องลูก</span>' +
      '</div>' +
      '<div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center">' +
        '<select id="buProject" class="btn project-select" style="' + inputStyle + '" onchange="buOnProjectChange()">' + projOpts + '</select>' +
        '<input type="text" id="buFile" class="dash-search" style="flex:1; min-width:220px" placeholder="' + escAttr(M.name) + '" value="' + escAttr(cfg.name) + '" oninput="buSaveCfg()">' +
        '<label style="display:flex; align-items:center; gap:6px; font-size:13px; cursor:pointer; white-space:nowrap">' +
          '<input type="checkbox" id="buAlsoAgent"' + (cfg.alsoAgent ? ' checked' : '') + ' style="width:auto; margin:0" onchange="buSaveCfg()"> อัปเดต agent ด้วย' +
        '</label>' +
      '</div>' +
      (_buMode !== 'lgr' ? '' :
        '<div style="display:flex; gap:14px; flex-wrap:wrap; align-items:center; margin-top:10px">' +
          '<label style="display:flex; align-items:center; gap:6px; font-size:13px; cursor:pointer; white-space:nowrap">' +
            '<input type="checkbox" id="buStopFirst"' + (cfg.stopFirst !== false ? ' checked' : '') + ' style="width:auto; margin:0" onchange="buSaveCfg()"> หยุดบอท LGR ก่อนอัปเดต (เฉพาะที่รันจากโฟลเดอร์ main)' +
          '</label>' +
          '<label style="display:flex; align-items:center; gap:6px; font-size:13px; white-space:nowrap">เปิดบอทหลังอัปเดต:' +
            '<input type="text" id="buRestart" class="dash-search" style="width:220px" placeholder="ว่าง = ไม่เปิด (เช่น login_uid.bat)" value="' + escAttr(cfg.restart || '') + '" oninput="buSaveCfg()">' +
          '</label>' +
        '</div>') +
      '<div style="font-size:12px; color:var(--text-dim); margin-top:8px; line-height:1.6">' +
        (_buMode === 'lgr'
          ? '• <b>เครื่องที่ไม่ติ๊ก จะไม่ถูกแตะเลย</b><br>' +
            '• ดึงโค้ด Line Ranger ตัวล่าสุดจาก <b>github.com/leokungYT/main</b> มาทับโฟลเดอร์ <b>main</b> ของเครื่องนั้น (เก็บ backup / backup-id ไว้, ล้าง img แล้วใส่ของใหม่)<br>' +
            '• ไฟล์ autoupdate-lg.bat ถูกส่งจากเว็บไปทับทุกครั้ง ไม่ต้องมีอยู่ในเครื่องก่อน · ผลลัพธ์ (สำเร็จ/ล้มเหลว) อ่านกลับมาแสดงที่การ์ดของแต่ละเครื่อง'
          : '• <b>เครื่องที่ไม่ติ๊ก จะไม่ถูกแตะเลย</b> — เครื่องที่ตั้งค่า/ใช้ฟังก์ชันคนละแบบจะไม่โดนทับ<br>' +
            '• <b>force-update.bat</b> = ปิดบอทที่ค้าง → ดึงโค้ดใหม่แบบเงียบ → เปิดบอทใหม่ (มีในบอท 3.3.2 ขึ้นไป)<br>' +
            '• เครื่องที่ยังเป็นเวอร์ชันเก่า เปลี่ยนชื่อไฟล์เป็น <b>login.bat</b> ได้ (ต้องไม่มีบอทรันอยู่ ไม่งั้นจะเปิดซ้อน)') +
      '</div>' +
      '<div class="pick-head" style="margin:12px 0 0">' +
        '<button class="btn btn-primary" onclick="buUpdateSelected()">⬆️ อัปเดตเครื่องที่ติ๊ก</button>' +
        '<button class="btn" onclick="buSendBatSelected()" title="ส่งไฟล์ ' + escAttr(cfg.name) + ' ไปวางในโฟลเดอร์โปรเจกต์ของเครื่องที่ติ๊ก">📤 ส่งไฟล์ให้เครื่องที่ติ๊ก</button>' +
        '<span id="buCount" style="font-size:12px; color:var(--text-dim); margin-left:6px">ติ๊กไว้ 0 / ' + _buAgents.length + ' เครื่อง</span>' +
        '<span style="flex:1"></span>' +
        '<button class="btn" onclick="buTickAll(true)">ติ๊กทุกเครื่อง</button>' +
        '<button class="btn" onclick="buTickAll(false)">เอาออกทั้งหมด</button>' +
      '</div>' +
    '</div>' +
    '<div class="mumu-grid">' + cards + '</div>';

  buCount();
}

async function buUpdateOne(i, quiet) {
  const a = _buAgents[i];
  if (!a) return false;
  const cfg = buCfgFor(i);
  const el = document.getElementById('bu_status_' + i);
  const setSt = (html) => { if (el) el.innerHTML = html; };
  const mname = a.name || a.hostname || a.agent_id;

  // เลือกโฟลว์จาก base ของการ์ดนี้ (ไม่ใช่ _buMode) — การ์ดที่เลือก main = LGR, pes = force-update
  if (buIsLgr(cfg)) return buUpdateOneLgr(i, quiet, cfg);

  const runOnce = () => mcReq(a.agent_id, 'request_run_file',
    { sub: 'start', base_match: cfg.base, name: cfg.name, hidden: false }, 60000);

  // ── ส่ง force-update.bat ตัวล่าสุดไปทับ "ทุกครั้ง" ก่อนรัน ─────────────────
  //    เครื่องที่เคยได้ไฟล์เวอร์ชันเก่า (v3.3.2) ยังมีบรรทัด taskkill /im pythonw.exe
  //    ซึ่งฆ่า agent.py ทิ้งไปด้วย -> เครื่องหลุดจาก dashboard ทั้งฟลีต
  //    ถ้าไม่ทับไว้ก่อน มันจะรันไฟล์เก่าที่ค้างอยู่ในเครื่องเสมอ
  if (cfg.name === 'force-update.bat') {
    setSt('<span style="color:var(--accent); font-size:12px">📤 ส่ง force-update.bat ตัวล่าสุดไปทับก่อน...</span>');
    try {
      await buSendBat(a.agent_id, cfg.base);
    } catch (e) {
      setSt('<span style="color:var(--danger); font-size:12px">❌ ส่งไฟล์ไม่สำเร็จ: ' + escHtml(String(e.message || e)) + '</span>');
      return false;
    }
  }

  setSt('<span style="color:var(--accent); font-size:12px">⏳ กำลังสั่งอัปเดต...</span>');
  let res = await runOnce();

  // เผื่อกรณีอื่นที่ไฟล์หาย (เช่นเปลี่ยนชื่อไฟล์เอง) -> ส่งให้แล้วรันซ้ำ
  if (res.error && /ไม่พบไฟล์|not found/i.test(res.error) && cfg.name === 'force-update.bat') {
    try {
      await buSendBat(a.agent_id, cfg.base);
      res = await runOnce();
    } catch (e) {
      setSt('<span style="color:var(--danger); font-size:12px">❌ ส่งไฟล์ไม่สำเร็จ: ' + escHtml(String(e.message || e)) + '</span>');
      return false;
    }
  }

  if (res.error) {
    setSt('<span style="color:' + (res.already_running ? 'var(--warning)' : 'var(--danger)') + '; font-size:12px">' +
          (res.already_running ? '⚠️ ' : '❌ ') + escHtml(res.error) + '</span>');
    if (!quiet) toast(mname + ': ' + res.error, res.already_running ? 'info' : 'error');
    return false;
  }

  const msg = '<span style="color:var(--success); font-size:12px">🟢 สั่ง <b>' + escHtml(res.name || cfg.name) + '</b> แล้ว · PID ' + escHtml(String(res.pid || '')) + '</span>';
  setSt(msg);

  if (cfg.alsoAgent) {
    setSt(msg + ' <span style="color:var(--accent); font-size:12px">· ⏳ อัปเดต agent...</span>');
    try {
      await updateOneAgent(a.agent_id);
      setSt(msg + ' <span style="color:var(--success); font-size:12px">· ✅ agent อัปเดตแล้ว</span>');
    } catch (e) {
      setSt(msg + ' <span style="color:var(--warning); font-size:12px">· ⚠️ agent: ' + escHtml(String(e.message || e)) + '</span>');
    }
  }

  if (!quiet) toast(mname + ': สั่งอัปเดตแล้ว', 'success');
  return true;
}

async function buUpdateSelected() {
  const idxs = buIncluded();
  if (!idxs.length) { toast('ยังไม่ได้ติ๊กเครื่อง (ติ๊กเครื่องที่จะอัปเดตก่อน)', 'error'); return; }
  const g = buCfg();
  // สรุปงาน: นับว่าแต่ละเครื่องจะไปอัปโปรเจกต์ไหน (รายเครื่องเลือกเองได้)
  const lines = idxs.map(i => {
    const a = _buAgents[i];
    const c = buCfgFor(i);
    const mname = a.name || a.hostname || a.agent_id;
    return '  • ' + mname + ' → ' + c.base + '\\' + c.name + (buIsLgr(c) ? ' (LGR GitHub)' : '');
  }).join('\n');
  const lgrAny = idxs.some(i => buIsLgr(buCfgFor(i)));
  const modeNote = !lgrAny ? '' :
    '\n\nโหมด LGR: ดึงจาก GitHub leokungYT/main' + (g.stopFirst ? ' · หยุดบอทก่อน' : '') +
    (g.restart ? ' · เปิด ' + g.restart + ' หลังเสร็จ' : '');
  if (!confirm('สั่งอัปเดต ' + idxs.length + ' เครื่องที่ติ๊กไว้ (ขนานพร้อมกัน) ?' +
               (g.alsoAgent ? ' + อัปเดต agent ด้วย' : '') + '\n\n' + lines + modeNote +
               '\n\nเครื่องที่ไม่ได้ติ๊กจะไม่ถูกแตะ')) return;

  // รันขนานทุกเครื่องพร้อมกัน — เร็วขึ้นมาก (เดิมรันทีละเครื่อง)
  // เครื่องแต่ละตัวโหลด GitHub แยกกัน ไม่ชนกัน + socket ของ agent แต่ละตัวแยกกัน
  toast('เริ่มสั่งอัปเดต ' + idxs.length + ' เครื่องพร้อมกัน...', 'success');
  const t0 = Date.now();
  let done = 0;
  const results = await Promise.allSettled(idxs.map(i =>
    buUpdateOne(i, true).then(res => {
      done++;
      return res;
    }).catch(e => {
      done++;
      return false;
    })
  ));
  const ok = results.filter(r => r.status === 'fulfilled' && r.value).length;
  const dt = ((Date.now() - t0) / 1000).toFixed(1);
  toast('อัปเดตเสร็จ: ' + ok + '/' + idxs.length + ' เครื่อง (' + dt + 's)',
        ok === idxs.length ? 'success' : 'error');
}

// ── อัปเดต agent ทางไกล (ดึงโค้ดใหม่ + รีสตาร์ท) ──
// ขนานได้ปลอดภัย — ส่งผ่าน _mcChain เหมือน mcReq (serialize แค่ emit+request_sent, แต่รอ response ขนานได้)
function updateOneAgent(agentId) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const done = (resp) => { if (settled) return; settled = true; if (resp && resp.error) reject(new Error(resp.error)); else resolve(resp || {}); };
    _mcChain = _mcChain.then(() => new Promise((next) => {
      let sent = false;
      const onSent = (d) => {
        sent = true;
        socket.once('response_' + d.request_id, (resp) => done(resp));
        setTimeout(() => done({ error: 'timeout (เครื่องอาจหลุด/ปิดไปแล้ว)' }), 25000);
        next();
      };
      socket.once('request_sent', onSent);
      setTimeout(() => {
        if (!sent) { socket.off('request_sent', onSent); done({ error: 'เครื่องไม่ออนไลน์หรือไม่ตอบ' }); next(); }
      }, 8000);
      socket.emit('request_self_update', { agent_id: agentId });
    }));
  });
}

async function updateSelectedAgents() {
  const agents = getSelectedAgents();
  if (!agents.length) { toast('ยังไม่ได้เลือกเครื่อง (ติ๊กเครื่องก่อน)', 'error'); return; }
  if (!confirm(`สั่งอัปเดต agent + รีสตาร์ท ${agents.length} เครื่องที่เลือก (ขนานพร้อมกัน) ?\n\nแต่ละเครื่องจะดึงโค้ดใหม่จาก GitHub แล้วรีสตาร์ทตัวเอง (หลุดแล้วกลับมาเองในไม่กี่วิ)`)) return;

  // รันขนานทุกเครื่อง — Promise.allSettled กัน reject หยุดทั้งก้อน
  toast(`เริ่มอัปเดต agent ${agents.length} เครื่องพร้อมกัน...`, 'success');
  const t0 = Date.now();
  const results = await Promise.allSettled(agents.map(a => {
    const mname = a.name || a.hostname || a.agent_id;
    return updateOneAgent(a.agent_id).then(res => {
      if (res && res.updated === false) {
        bcLog(`✅ <b>${escHtml(mname)}</b> → เป็นเวอร์ชันล่าสุดอยู่แล้ว (ไม่ต้องอัปเดต)`, false);
      } else {
        bcLog(`⬆️ <b>${escHtml(mname)}</b> → มีของใหม่! กำลังอัปเดต + รีสตาร์ท...`, false);
      }
      return true;
    }).catch(e => {
      const msg = String(e.message || e);
      const isOld = /unknown action/i.test(msg);
      bcLog(`❌ <b>${escHtml(mname)}</b> → ${isOld ? 'agent เก่ายังไม่รองรับ (ต้องอัปเดตด้วยมือครั้งแรกก่อน)' : escHtml(msg)}`, true);
      return false;
    });
  }));
  const ok = results.filter(r => r.status === 'fulfilled' && r.value).length;
  const dt = ((Date.now() - t0) / 1000).toFixed(1);
  toast(`เช็กอัปเดต ${ok}/${agents.length} เครื่องเสร็จ (${dt}s)`,
        ok === agents.length ? 'success' : 'error');
}

// ── 🔧 Fix-All: คลิกเดียวสั่งทุกเครื่อง online รัน FIX-ALL.bat (ขนาน) ──
// ไฟล์ FIX-ALL.bat อยู่ใน main repo (leokungYT/main) - จะถูกดึงมากับ autoupdate-lg
// ทำ: pull code ใหม่ + restart swap_bot + flush DNS + restart agent
async function fixAllAgents() {
  const agents = (agentsData || []).filter(a => a && a.agent_id);
  if (!agents.length) { toast('ไม่พบ agent online', 'error'); return; }
  if (!confirm(`🔧 สั่ง FIX-ALL ${agents.length} เครื่อง online (ขนาน) ?\n\n` +
               `แต่ละเครื่องจะ:\n` +
               `  1. หยุด swap_bot.py\n` +
               `  2. flush DNS + reset network\n` +
               `  3. autoupdate-lg.bat (pull code)\n` +
               `  4. restart swap_bot.py (version ใหม่)\n` +
               `  5. restart agent.py ถ้าหยุด\n\n` +
               `agent อาจหลุดชั่วครู่แล้วกลับมาเอง (~30s)`)) return;

  toast(`เริ่ม Fix-All ${agents.length} เครื่องพร้อมกัน...`, 'success');
  const t0 = Date.now();
  const results = await Promise.allSettled(agents.map(a => {
    const mname = a.name || a.hostname || a.agent_id;
    return mcReq(a.agent_id, 'request_run_file', {
      sub: 'start', base_match: 'main', name: 'FIX-ALL.bat',
      hidden: true, force: true
    }, 60000).then(res => {
      if (res && res.error) {
        bcLog(`❌ <b>${escHtml(mname)}</b> → ${escHtml(res.error)}`, true);
        return false;
      }
      bcLog(`🔧 <b>${escHtml(mname)}</b> → FIX-ALL started (PID ${escHtml(String(res.pid || ''))})`, false);
      return true;
    }).catch(e => {
      bcLog(`❌ <b>${escHtml(mname)}</b> → ${escHtml(String(e.message || e))}`, true);
      return false;
    });
  }));
  const ok = results.filter(r => r.status === 'fulfilled' && r.value).length;
  const dt = ((Date.now() - t0) / 1000).toFixed(1);
  toast(`Fix-All ส่งแล้ว ${ok}/${agents.length} เครื่อง (${dt}s) - รอ 30s เช็ก dashboard`,
        ok === agents.length ? 'success' : 'error');
}

// ═══════════════════════════════════════════════════════════
//  LIVE VIEW / PC MONITOR (ดูหน้าจอเครื่องลูกแบบสด)
// ═══════════════════════════════════════════════════════════
let liveScope = 'ALL';
let livePage = 0;
let liveGen = 0;              // generation กันมี loop ซ้อนกัน
const LIVE_PAGE_SIZE = 10;
// เลือก "All PCs" = แสดงทุกจอที่เชื่อมอยู่ในหน้าเดียว (ไม่แบ่งหน้า) ดูภาพรวมง่ายๆ
// ถ้าเจาะดูเครื่องเดียว (ซูม) ก็มีจอเดียวอยู่แล้ว ขนาดหน้าไม่มีผล
function liveEffPageSize() {
  return liveScope === 'ALL' ? Math.max(1, liveFilteredAgents().length) : LIVE_PAGE_SIZE;
}

function liveFilteredAgents() {
  const all = agentsData || [];
  return liveScope === 'ALL' ? all : all.filter(a => a.agent_id === liveScope);
}
function liveCurrentPageAgents() {
  const agents = liveFilteredAgents();
  const ps = liveEffPageSize();
  const totalPages = Math.max(1, Math.ceil(agents.length / ps));
  if (livePage >= totalPages) livePage = totalPages - 1;
  if (livePage < 0) livePage = 0;
  return agents.slice(livePage * ps, (livePage + 1) * ps);
}

function openLiveView() {
  currentAgent = null;
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  livePage = 0;
  renderLiveView();
  const gen = ++liveGen;
  liveLoop(gen);
}

function renderLiveView() {
  const content = document.getElementById('contentArea');
  const all = liveFilteredAgents();
  const totalPages = Math.max(1, Math.ceil(all.length / liveEffPageSize()));
  if (livePage >= totalPages) livePage = totalPages - 1;
  const pageAgents = liveCurrentPageAgents();

  const options = `<option value="ALL"${liveScope === 'ALL' ? ' selected' : ''}>🖥️ All PCs</option>` +
    (agentsData || []).map(a => `<option value="${escAttr(a.agent_id)}"${liveScope === a.agent_id ? ' selected' : ''}>🖥️ ${escHtml(a.name || a.hostname || a.agent_id)}</option>`).join('');

  const cards = pageAgents.length ? pageAgents.map(a => {
    const mname = a.name || a.hostname || a.agent_id;
    const aid = escAttr(a.agent_id);
    return `
    <div class="pc-tile" onclick="liveToggleZoom('${aid}')" title="คลิกเพื่อซูม/ยกเลิกซูม">
      <div class="pc-shot">
        <img data-aid="${aid}" alt="${escHtml(mname)}">
        <div class="pc-noimg" data-noimg="${aid}">⏳ กำลังโหลดภาพ...</div>
      </div>
      <div class="pc-tile-bar">
        <span>🖥️ ${escHtml(mname)}</span>
        <span class="pc-live-dot" data-st="${aid}">●</span>
      </div>
    </div>`;
  }).join('') : '<div class="empty-state" style="grid-column:1/-1"><div class="icon">🖥️</div><h3>No PCs found</h3><p>ยังไม่มีเครื่องลูกออนไลน์</p></div>';

  // ตอนซูมเครื่องเดียว ‹ › ให้เดินไปเครื่องถัดไป (เมื่อก่อนมันเทาค้างเพราะมีหน้าเดียว กดไม่ได้)
  const zoomed = liveScope !== 'ALL';
  const zi = zoomed ? (agentsData || []).findIndex(a => a.agent_id === liveScope) : -1;
  const zTotal = (agentsData || []).length;
  const pager = zoomed
    ? `<button class="btn" onclick="liveStepPc(-1)" ${zTotal < 2 ? 'disabled' : ''}>‹</button>
       <span>PC ${zi + 1} of ${zTotal}</span>
       <button class="btn" onclick="liveStepPc(1)" ${zTotal < 2 ? 'disabled' : ''}>›</button>`
    : `<button class="btn" onclick="liveGoPage(livePage-1)" ${livePage === 0 ? 'disabled' : ''}>‹</button>
       <span>Page ${livePage + 1} of ${totalPages}</span>
       <button class="btn" onclick="liveGoPage(livePage+1)" ${livePage >= totalPages - 1 ? 'disabled' : ''}>›</button>`;

  content.innerHTML = `
    <div class="toolbar">
      <h2 style="flex:1; font-size:18px">🖥️ PC Monitor — Live View
        <span style="color:var(--text-dim); font-weight:400; font-size:13px">(${all.length} PCs${zoomed ? '' : ' · ทุกจอในหน้าเดียว'})</span></h2>
      ${livePagerButtons(totalPages, zoomed)}
      <select class="btn project-select" onchange="liveScope=this.value; livePage=0; renderLiveView()">${options}</select>
    </div>
    <div class="pc-grid${zoomed ? ' single' : ''}" id="pcGrid">${cards}</div>
    <div class="pc-pager">${pager}</div>`;
}

// ปุ่มเลขหน้าบนแถบบนขวา — กดกระโดดหน้าได้เลย ไม่ต้องเลื่อนลงไปหาปุ่มข้างล่าง
function livePagerButtons(totalPages, zoomed) {
  if (zoomed || totalPages <= 1) return '';
  let btns = '';
  for (let i = 0; i < totalPages; i++) {
    btns += `<button class="btn live-page-btn${i === livePage ? ' active' : ''}"
              onclick="liveGoPage(${i})" title="หน้า ${i + 1}">${i + 1}</button>`;
  }
  return `<div class="live-pages">${btns}</div>`;
}

function liveGoPage(p) {
  const totalPages = Math.max(1, Math.ceil(liveFilteredAgents().length / liveEffPageSize()));
  livePage = Math.min(Math.max(0, p), totalPages - 1);
  renderLiveView();
}

// เดินไปเครื่องก่อนหน้า/ถัดไปตอนซูมอยู่ (วนกลับต้นเมื่อสุดทาง)
function liveStepPc(delta) {
  const all = agentsData || [];
  if (all.length < 2) return;
  const i = all.findIndex(a => a.agent_id === liveScope);
  if (i < 0) return;
  liveScope = all[(i + delta + all.length) % all.length].agent_id;
  renderLiveView();
}

function liveToggleZoom(aid) {
  liveScope = (liveScope === aid) ? 'ALL' : aid;
  livePage = 0;
  renderLiveView();
}

function screenshotOnAgent(agentId) {
  return new Promise((resolve, reject) => {
    let settled = false, rid = null, onResp = null;
    const onSent = (data) => {
      rid = data.request_id;
      onResp = (resp) => {
        if (settled) return;
        settled = true;
        socket.off('response_' + rid, onResp);
        if (resp.error) reject(new Error(resp.error)); else resolve(resp);
      };
      socket.once('response_' + rid, onResp);
    };
    socket.once('request_sent', onSent);
    socket.emit('request_screenshot', { agent_id: agentId, width: 720, quality: 55 });
    setTimeout(() => {
      if (settled) return;
      settled = true;
      socket.off('request_sent', onSent);                 // เก็บกวาด listener กัน browser บวม
      if (rid && onResp) socket.off('response_' + rid, onResp);
      reject(new Error('timeout'));
    }, 12000);
  });
}

// ลูปรีเฟรชภาพ: ทำทีละเครื่อง (กัน request_sent ชนกัน) แล้ววนใหม่ หยุดเองเมื่อออกจากหน้า
async function liveLoop(gen) {
  while (gen === liveGen && document.getElementById('pcGrid')) {
    const agents = liveCurrentPageAgents();
    if (!agents.length) { await _sleep(1000); continue; }
    for (const a of agents) {
      if (gen !== liveGen || !document.getElementById('pcGrid')) return;
      const st = document.querySelector('#pcGrid [data-st="' + cssEsc(a.agent_id) + '"]');
      try {
        const res = await screenshotOnAgent(a.agent_id);
        if (gen !== liveGen) return;
        const img = document.querySelector('#pcGrid img[data-aid="' + cssEsc(a.agent_id) + '"]');
        const no = document.querySelector('#pcGrid [data-noimg="' + cssEsc(a.agent_id) + '"]');
        if (img && res.image) {
          img.src = 'data:image/jpeg;base64,' + res.image;
          img.style.display = 'block';
          if (no) no.style.display = 'none';
          if (st) { st.textContent = '🟢 live'; st.style.color = 'var(--success)'; }
        }
      } catch (e) {
        if (st) { st.textContent = '⚠️ ' + String(e.message || e).slice(0, 24); st.style.color = 'var(--warning)'; }
        const no = document.querySelector('#pcGrid [data-noimg="' + cssEsc(a.agent_id) + '"]');
        if (no) no.textContent = '⚠️ ดูภาพไม่ได้';
      }
    }
    await _sleep(500);   // เว้นจังหวะก่อนรอบใหม่
  }
}

function _sleep(ms) { return new Promise(r => setTimeout(r, ms)); }
function cssEsc(s) { return String(s).replace(/["\\]/g, '\\$&'); }

// ═══════════════════════════════════════════════════════════
//  SOCKET CONNECTION
// ═══════════════════════════════════════════════════════════
function initSocket() {
  socket = io({ transports: ['polling', 'websocket'] });

  socket.on('connect', () => {
    socket.emit('web_register', {});
    document.getElementById('connStatus').className = 'status-badge status-online';
    document.getElementById('connStatus').textContent = '● เชื่อมต่อแล้ว';
  });

  socket.on('disconnect', () => {
    document.getElementById('connStatus').className = 'status-badge status-offline';
    document.getElementById('connStatus').textContent = '● ขาดการเชื่อมต่อ';
  });

  socket.on('agents_updated', (agents) => {
    renderAgents(agents);
  });

  socket.on('error', (data) => {
    toast(data.message, 'error');
  });
}

// ═══════════════════════════════════════════════════════════
//  RENDER AGENTS
// ═══════════════════════════════════════════════════════════
function agentSortKey(a) {
  // เรียงเป็น 2 กลุ่ม: ชื่อปกติ (pc_1..pc_16) กลุ่ม 0 ก่อน, ชื่อขึ้นต้นเลขด้วย n (pc_n01..pc_n115) กลุ่ม 1 ต่อท้าย
  // แต่ละกลุ่มเรียงตามเลขในชื่อ (pc_n01 -> 1, pc_n115 -> 115) — ถ้าไม่มีเลขให้ไปท้ายสุด
  const name = (a.name || a.hostname || a.agent_id || '').toLowerCase();
  const nMatch = name.match(/n0*(\d+)/);   // เลขที่นำหน้าด้วย n เช่น n01, n115 → กลุ่มหลัง
  if (nMatch) return [1, parseInt(nMatch[1], 10)];
  const m = name.match(/(\d+)/);
  return [0, m ? parseInt(m[1], 10) : Number.MAX_SAFE_INTEGER];
}
function sortAgents(list) {
  return [...(list || [])].sort((a, b) => {
    const ka = agentSortKey(a), kb = agentSortKey(b);
    if (ka[0] !== kb[0]) return ka[0] - kb[0];   // กลุ่ม: ปกติก่อน แล้วค่อย n-series
    if (ka[1] !== kb[1]) return ka[1] - kb[1];   // แล้วเรียงตามเลข
    return String(a.name || a.hostname || '').localeCompare(String(b.name || b.hostname || ''));
  });
}

// ── แบ่งหน้ารายชื่อเครื่องใน sidebar (เครื่องเยอะแล้วเลื่อนหายาว) ──
const AGENT_PAGE_SIZE = 12;
let agentPage = 0;

function agentTotalPages() {
  return Math.max(1, Math.ceil((agentsData || []).length / AGENT_PAGE_SIZE));
}
function goAgentPage(p) {
  agentPage = Math.min(Math.max(0, p), agentTotalPages() - 1);
  renderAgents(agentsData);
}
function agentPagerHtml() {
  const total = agentTotalPages();
  if (total <= 1) return '';
  let nums = '';
  for (let i = 0; i < total; i++) {
    nums += `<button class="btn${i === agentPage ? ' active' : ''}" onclick="goAgentPage(${i})" title="หน้า ${i + 1}">${i + 1}</button>`;
  }
  const from = agentPage * AGENT_PAGE_SIZE + 1;
  const to = Math.min((agentPage + 1) * AGENT_PAGE_SIZE, agentsData.length);
  return `<div class="agent-pager">
    <button class="btn" onclick="goAgentPage(agentPage-1)" ${agentPage === 0 ? 'disabled' : ''} title="หน้าก่อนหน้า">‹</button>
    ${nums}
    <button class="btn" onclick="goAgentPage(agentPage+1)" ${agentPage >= total - 1 ? 'disabled' : ''} title="หน้าถัดไป">›</button>
    <span class="ap-info">${from}-${to} / ${agentsData.length}</span>
  </div>`;
}

function renderAgents(agents) {
  agentsData = sortAgents(agents);   // เรียงตามเลขในชื่อ (มีผลกับ sidebar + dropdown + broadcast + live view)
  const el = document.getElementById('agentList');
  if (!agentsData.length) {
    el.innerHTML = '<div class="no-agents">⏳<br>รอเครื่องลูกเชื่อมต่อ...<br><small>เปิด agent.py ที่เครื่องลูก</small></div>';
    return;
  }
  if (agentPage >= agentTotalPages()) agentPage = agentTotalPages() - 1;
  const pageAgents = agentsData.slice(agentPage * AGENT_PAGE_SIZE, (agentPage + 1) * AGENT_PAGE_SIZE);
  el.innerHTML = agentPagerHtml() + pageAgents.map(a => `
    <div class="agent-card ${currentAgent === a.agent_id ? 'active' : ''}"
         onclick="selectAgent('${a.agent_id}')">
      <div class="dot"></div>
      <h3>🖥️ ${escHtml(a.name || a.hostname)}</h3>
      <div class="meta">${escHtml(a.name ? a.hostname : a.agent_id)}</div>
      <div class="meta">${escHtml(a.ip)}</div>
      <div class="meta" style="margin-top:4px; color: var(--text-dim)">${escHtml(a.os_info)}</div>
      <button class="power-btn" title="ปิดโปรแกรม agent ที่เครื่องนี้"
              onclick="event.stopPropagation(); shutdownAgent('${escAttr(a.agent_id)}','${escAttr(a.name || a.hostname)}')">⏻</button>
    </div>
  `).join('');
}

function shutdownAgent(agentId, name) {
  if (!confirm(`ปิดโปรแกรม agent ที่เครื่อง "${name}" ?\n\n⚠️ เครื่องนี้จะหลุดการเชื่อมต่อทันที และจะกลับมาก็ต่อเมื่อเปิด agent ใหม่ที่เครื่องนั้นเอง`)) return;
  socket.emit('request_shutdown', { agent_id: agentId });
  toast('⏻ ส่งคำสั่งปิด agent: ' + name, 'success');
}

// ═══════════════════════════════════════════════════════════
//  AGENT SELECTION & BROWSING
// ═══════════════════════════════════════════════════════════
// ── ล็อกโปรเจกต์: เลือกครั้งเดียว แล้วทุกเครื่องที่กดต่อจากนี้เปิดโปรเจกต์เดียวกัน ──
// เก็บเป็นชื่อโฟลเดอร์ท้ายสุด (เช่น 'main') เพราะ path เต็มของแต่ละเครื่องไม่เหมือนกัน
// (C:\Users\Administrator\... กับ C:\Users\t\...) + จำไว้ใน localStorage ให้ข้ามการรีเฟรชได้
let lockedProject = null;
try { lockedProject = localStorage.getItem('lockedProject') || null; } catch (e) {}

function setLockedProject(name) {
  lockedProject = name ? String(name).toLowerCase() : null;
  try {
    if (lockedProject) localStorage.setItem('lockedProject', lockedProject);
    else localStorage.removeItem('lockedProject');
  } catch (e) {}
}

// เลือกโปรเจกต์จาก dropdown → ล็อกไว้ใช้กับทุกเครื่อง แล้วเปิดโฟลเดอร์นั้นของเครื่องปัจจุบัน
function pickProject(fullPath) {
  if (!fullPath) return;
  setLockedProject(baseName(fullPath));
  loadDir(fullPath);
}

function clearLockedProject() {
  setLockedProject(null);
  toast('ปลดล็อกโปรเจกต์แล้ว — กดเครื่องอื่นจะเปิดโฟลเดอร์แรกตามเดิม', 'success');
  if (currentPath) loadDir(currentPath);
}

// โฟลเดอร์เริ่มต้นของเครื่องนั้น: ใช้โปรเจกต์ที่ล็อกไว้ก่อน ถ้าเครื่องนั้นไม่มีค่อยใช้ตัวแรก
function agentStartPath(a) {
  const allowed = (a && a.allowed_paths) || [];
  if (!allowed.length) return '';
  if (lockedProject) {
    const hit = allowed.find(p => baseName(p).toLowerCase() === lockedProject);
    if (hit) return hit;
  }
  return allowed[0];
}

function selectAgent(agentId) {
  currentAgent = agentId;
  currentPath = '';
  document.querySelectorAll('.agent-card').forEach(c => c.classList.remove('active'));
  event.currentTarget.classList.add('active');
  // ถ้าเครื่องลูกจำกัดโฟลเดอร์ไว้ → เข้าโฟลเดอร์นั้นตรงๆ (ข้ามหน้าเลือกไดรฟ์ที่อาจค้าง)
  const a = agentsData.find(x => x.agent_id === agentId);
  loadDir(agentStartPath(a));
}

function loadDir(path) {
  currentPath = path;
  showLoading('กำลังโหลดรายการไฟล์จากเครื่อง...');
  const requestedAgent = currentAgent;
  rpc(requestedAgent, 'request_list_dir', { path: path }, 0).then(resp => {
    if (currentAgent !== requestedAgent || currentPath !== path) return;
    if (resp && resp.error) {
      toast(resp.error, 'error');
      showEmpty('เกิดข้อผิดพลาด: ' + resp.error);
      return;
    }
    currentFiles = (resp && resp.files) || [];
    renderFiles(currentFiles, (resp && resp.path) || path);
  });
}

// ═══════════════════════════════════════════════════════════
//  RENDER FILES
// ═══════════════════════════════════════════════════════════
let _fileRenderToken = 0;

function fileRowHtml(f, i, disabled) {
  const off = disabled ? ' disabled' : '';
  return `
    <tr ${f.name === '..' ? '' : `data-row="${i}"`} ondblclick="${f.is_dir ? `loadDir('${escAttr(f.full_path)}')` : `downloadFile('${escAttr(f.full_path)}', '${escAttr(f.name)}')`}">
      <td style="text-align:center" onclick="event.stopPropagation()" ondblclick="event.stopPropagation()">
        ${f.name === '..' ? '' : `<input type="checkbox" class="file-check" data-index="${i}"${off}>`}
      </td>
      <td><div class="file-name"><span class="file-icon">${f.is_dir ? '📂' : getFileIcon(f.name)}</span>${escHtml(f.name)}</div></td>
      <td class="file-size">${f.is_dir ? '-' : formatSize(f.size)}</td>
      <td class="file-date">${f.modified || '-'}</td>
      <td><div class="file-actions">
        ${!f.is_dir ? `<button class="btn"${off} onclick="event.stopPropagation(); downloadFile('${escAttr(f.full_path)}', '${escAttr(f.name)}')">💾</button>` : ''}
        <button class="btn"${off} onclick="event.stopPropagation(); startRename('${escAttr(f.full_path)}', '${escAttr(f.name)}')">✏️</button>
        <button class="btn btn-danger"${off} onclick="event.stopPropagation(); deleteFile('${escAttr(f.full_path)}', '${escAttr(f.name)}')">🗑️</button>
      </div></td>
    </tr>`;
}

function renderFiles(files, path) {
  const renderToken = ++_fileRenderToken;
  const content = document.getElementById('contentArea');
  const agent = agentsData.find(a => a.agent_id === currentAgent);
  const allowed = (agent && agent.allowed_paths) || [];

  // Sort: folders first, then by name
  files.sort((a, b) => {
    if (a.is_dir !== b.is_dir) return a.is_dir ? -1 : 1;
    return a.name.localeCompare(b.name);
  });

  const breadcrumb = buildBreadcrumb(path);
  const projectSelect = allowed.length ? `
      <select class="btn project-select" onchange="pickProject(this.value)" title="เลือกโปรเจกต์ — เลือกแล้วจะล็อกไว้ใช้กับทุกเครื่อง">
        ${allowed.map(p => `<option value="${escHtml(p)}" ${sameRoot(path, p) ? 'selected' : ''}>📁 ${escHtml(projectLabel(p))}</option>`).join('')}
      </select>` : '';
  // ป้ายบอกว่าล็อกโปรเจกต์ไหนไว้ + ปุ่มปลดล็อก
  const lockChip = lockedProject ? `
      <span class="proj-lock" title="กดเครื่องไหนก็เปิดโปรเจกต์นี้ให้เลย (ถ้าเครื่องนั้นมีโฟลเดอร์นี้)">
        🔒 ล็อก: ${escHtml(projectLabel(lockedProject))}
        <button onclick="clearLockedProject()" title="ปลดล็อก">✕</button>
      </span>` : '';

  // นับจำนวนไฟล์/โฟลเดอร์ที่เหลือในโฟลเดอร์นี้ (ไม่นับ ".." ที่เป็นปุ่มย้อนกลับ)
  const realItems = files.filter(f => f.name !== '..');
  const fileCount = realItems.filter(f => !f.is_dir).length;
  const dirCount = realItems.filter(f => f.is_dir).length;

  const initialCount = Math.min(files.length, 200);
  const isProgressive = files.length > initialCount;
  const initialPercent = files.length ? Math.floor(initialCount * 100 / files.length) : 100;
  content.innerHTML = `
    <div class="toolbar">
      ${projectSelect}
      ${lockChip}
      <div class="breadcrumb">${breadcrumb}</div>
      <button class="btn" id="btnDownloadSel" onclick="downloadSelected()"${isProgressive ? ' disabled' : ''}>💾 โหลดที่เลือก</button>
      <button class="btn" id="btnTransfer" onclick="openTransfer()" title="ย้าย/คัดลอกไฟล์ที่เลือกไปเครื่องอื่น"${isProgressive ? ' disabled' : ''}>📦 ย้ายไปเครื่องอื่น</button>
      <button class="btn btn-danger" id="btnDeleteSel" onclick="deleteSelected()"${isProgressive ? ' disabled' : ''}>🗑️ ลบที่เลือก</button>
      <button class="btn" onclick="loadDir(currentPath)">🔄 รีเฟรช</button>
      <button class="btn btn-primary" onclick="openUpload()">📤 อัปโหลด</button>
      <div class="select-n" title="กรอกจำนวน แล้วเลือกไฟล์ตั้งแต่บนสุดตามจำนวนนั้น">
        <input type="number" id="selectNInput" min="1" placeholder="เลือกกี่ไฟล์" onkeydown="if(event.key==='Enter')selectFirstN()"${isProgressive ? ' disabled' : ''}>
        <button class="btn" onclick="selectFirstN()"${isProgressive ? ' disabled' : ''}>✅ เลือกจำนวน</button>
      </div>
      <span class="file-count" title="จำนวนไฟล์ที่เหลือในโฟลเดอร์นี้">📄 เหลือ <b>${fileCount}</b> ไฟล์${dirCount ? ` <span class="dim">· ${dirCount} โฟลเดอร์</span>` : ''}</span>
      <div class="file-render-progress" id="fileRenderProgress" role="status" aria-live="polite"${isProgressive ? '' : ' style="display:none"'}>
        <span id="fileRenderLabel">กำลังแสดงไฟล์ ${initialCount.toLocaleString()} / ${files.length.toLocaleString()} (${initialPercent}%)</span>
        <div class="file-render-track" role="progressbar" aria-label="ความคืบหน้าการแสดงไฟล์" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${initialPercent}">
          <div class="file-render-fill" id="fileRenderFill" style="width:${initialPercent}%"></div>
        </div>
      </div>
      <span class="file-count sel-chip" id="selChip" style="display:none" title="จำนวนไฟล์ที่เลือกอยู่">✅ เลือก <b>0</b> ไฟล์</span>
    </div>
    ${files.length === 0 ? '<div class="empty-state"><div class="icon">📭</div><h3>โฟลเดอร์ว่าง</h3></div>' : `
    <div class="table-scroll">
    <table class="file-table">
      <thead>
        <tr>
          <th style="width:36px; text-align:center"><input type="checkbox" id="selectAll" onclick="toggleSelectAll(this)" title="เลือกทั้งหมด"${isProgressive ? ' disabled' : ''}></th>
          <th style="width:46%">ชื่อ</th>
          <th>ขนาด</th>
          <th>แก้ไขล่าสุด</th>
          <th style="width:140px"></th>
        </tr>
      </thead>
      <tbody id="fileRows"></tbody>
    </table>
    </div>
    `}
  `;
  const rows = document.getElementById('fileRows');
  let cursor = 0;
  const appendBatch = (end) => {
    rows.insertAdjacentHTML('beforeend', files.slice(cursor, end)
      .map((f, offset) => fileRowHtml(f, cursor + offset, isProgressive)).join(''));
    cursor = end;
  };
  if (files.length) appendBatch(initialCount);
  if (isProgressive) {
    const appendNextBatch = () => {
      if (renderToken !== _fileRenderToken || !rows.isConnected) return;
      appendBatch(Math.min(cursor + 300, files.length));
      const progress = document.getElementById('fileRenderProgress');
      if (cursor < files.length) {
        const percent = Math.floor(cursor * 100 / files.length);
        const label = document.getElementById('fileRenderLabel');
        const fill = document.getElementById('fileRenderFill');
        const track = progress && progress.querySelector('[role="progressbar"]');
        if (label) label.textContent = `กำลังแสดงไฟล์ ${cursor.toLocaleString()} / ${files.length.toLocaleString()} (${percent}%)`;
        if (fill) fill.style.width = `${percent}%`;
        if (track) track.setAttribute('aria-valuenow', percent);
        requestAnimationFrame(appendNextBatch);
        return;
      }
      rows.querySelectorAll('input, button').forEach(el => { el.disabled = false; });
      const selectAll = document.getElementById('selectAll');
      if (selectAll) selectAll.disabled = false;
      const selectNInput = document.getElementById('selectNInput');
      const selectNButton = selectNInput && selectNInput.nextElementSibling;
      if (selectNInput) selectNInput.disabled = false;
      if (selectNButton) selectNButton.disabled = false;
      const label = document.getElementById('fileRenderLabel');
      const fill = document.getElementById('fileRenderFill');
      const track = progress && progress.querySelector('[role="progressbar"]');
      if (label) label.textContent = `แสดงไฟล์ครบ ${files.length.toLocaleString()} / ${files.length.toLocaleString()} (100%)`;
      if (fill) fill.style.width = '100%';
      if (track) track.setAttribute('aria-valuenow', 100);
      updateSelectedCount();
    };
    requestAnimationFrame(appendNextBatch);
  }
  updateSelectedCount();
}

function baseName(p) {
  return (p || '').split(/[\\\/]/).filter(Boolean).pop() || p;
}
// ชื่อโปรเจกต์ที่โชว์ให้สวย (โฟลเดอร์ main = เกม Line Ranger)
const PROJECT_LABELS = { 'main': 'Line Ranger' };
function projectLabel(p) {
  const b = baseName(p);
  return PROJECT_LABELS[String(b).toLowerCase()] || b;
}
function sameRoot(path, base) {
  if (!path || !base) return false;
  const np = path.replace(/\\/g, '/').toLowerCase();
  const nb = base.replace(/\\/g, '/').toLowerCase();
  return np === nb || np.indexOf(nb + '/') === 0;
}

function buildBreadcrumb(path) {
  if (!path) return `<span onclick="loadDir('')">💻 ${escHtml(currentAgent)}</span>`;

  // Handle Windows paths
  let parts;
  const isWin = path.includes('\\') || /^[A-Z]:/i.test(path);
  const sep = isWin ? '\\' : '/';
  parts = path.split(/[\\\/]/).filter(Boolean);

  let crumbs = `<span onclick="loadDir('')">💻 ${escHtml(currentAgent)}</span>`;
  let accumulated = '';

  for (let i = 0; i < parts.length; i++) {
    accumulated += (i === 0 && isWin ? '' : sep) + parts[i];
    if (i === 0 && isWin && !accumulated.endsWith(':')) {
      // keep going
    }
    crumbs += `<span class="sep"> ▸ </span><span onclick="loadDir('${escAttr(accumulated)}')">${escHtml(parts[i])}</span>`;
  }
  return crumbs;
}

// ═══════════════════════════════════════════════════════════
//  FILE OPERATIONS
// ═══════════════════════════════════════════════════════════

// Download
// ดาวน์โหลดจากเครื่องที่ระบุชัด (ไม่ยึดกับ currentAgent) — ใช้ในหน้า dashboard ที่ไม่ได้คลิกเลือกเครื่องก่อน
function downloadFileFrom(agentId, filePath, fileName) {
  const prev = currentAgent;
  currentAgent = agentId;
  try { downloadFile(filePath, fileName); }
  finally { currentAgent = prev; }
}

function downloadFile(filePath, fileName) {
  toast('กำลังดาวน์โหลด ' + fileName + '...', 'info');

  socket.once('request_sent', (data) => {
    let chunks = [];

    socket.on('file_chunk_' + data.request_id, (chunk) => {
      if (chunk.error) {
        toast('ดาวน์โหลดล้มเหลว: ' + chunk.error, 'error');
        socket.off('file_chunk_' + data.request_id);
        return;
      }
      // ถอดทีละ chunk (ห้าม join ก่อน — base64 ของแต่ละ chunk มี '=' ปิดท้าย ต่อกันแล้ว atob พัง)
      try {
        chunks.push(b64ToBytes(chunk.data));
      } catch (e) {
        socket.off('file_chunk_' + data.request_id);
        toast('ดาวน์โหลดล้มเหลว: ถอดรหัสไฟล์ไม่ได้', 'error');
        return;
      }

      if (chunk.is_last) {
        socket.off('file_chunk_' + data.request_id);
        const arr = concatBytes(chunks);
        const blob = new Blob([arr]);
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = fileName;
        a.click();
        URL.revokeObjectURL(url);
        toast('ดาวน์โหลด ' + fileName + ' สำเร็จ!', 'success');
      }
    });

    socket.on('response_' + data.request_id, (resp) => {
      socket.off('response_' + data.request_id);
      if (resp.error) {
        toast('ดาวน์โหลดล้มเหลว: ' + resp.error, 'error');
      }
    });
  });

  socket.emit('request_download', { agent_id: currentAgent, path: filePath });
}

// ── Bulk select / delete / download ──
function toggleSelectAll(cb) {
  document.querySelectorAll('.file-check').forEach(x => x.checked = cb.checked);
  updateSelectedCount();
}

// นับไฟล์ที่เลือกอยู่แบบสด ๆ → โชว์ชิป "เลือก N ไฟล์" + ตัวเลขบนปุ่ม (ที่เลือก/ย้าย/ลบ)
function updateSelectedCount() {
  const n = document.querySelectorAll('.file-check:checked').length;
  const chip = document.getElementById('selChip');
  if (chip) {
    chip.style.display = n ? 'flex' : 'none';
    const b = chip.querySelector('b');
    if (b) b.textContent = n;
  }
  const setBtn = (id, base) => {
    const el = document.getElementById(id);
    if (el) el.textContent = n ? (base + ' (' + n + ')') : base;
  };
  setBtn('btnDownloadSel', '💾 โหลดที่เลือก');
  setBtn('btnTransfer', '📦 ย้ายไปเครื่องอื่น');
  setBtn('btnDeleteSel', '🗑️ ลบที่เลือก');
}

// ระหว่างลากคลุม อัปเดตตัวนับแค่เฟรมละครั้ง (กันหน่วงตอนไฟล์เยอะ)
let _selCountRAF = null;
function scheduleSelCount() {
  if (_selCountRAF) return;
  _selCountRAF = requestAnimationFrame(() => { _selCountRAF = null; updateSelectedCount(); });
}

// เลือกไฟล์ N อันแรก (บนสุด) ตามจำนวนที่กรอก เช่น มี 2000 กรอก 1000 = ติ๊ก 1000 อันแรก
function selectFirstN() {
  const inp = document.getElementById('selectNInput');
  const boxes = Array.from(document.querySelectorAll('.file-check'));   // เรียงตามลำดับที่แสดง (บน→ล่าง)
  if (!boxes.length) { toast('โฟลเดอร์นี้ไม่มีไฟล์ให้เลือก', 'info'); return; }
  let n = parseInt(inp && inp.value, 10);
  if (isNaN(n) || n < 1) { toast('กรอกจำนวนไฟล์ที่ต้องการเลือก (ตัวเลข)', 'info'); if (inp) inp.focus(); return; }
  const capped = Math.min(n, boxes.length);
  boxes.forEach((cb, i) => cb.checked = i < capped);   // เลือก N อันแรก, ที่เหลือไม่เลือก
  _lastCheckIndex = null;
  updateSelectedCount();
  toast('เลือก ' + capped + ' ไฟล์แรกแล้ว' + (n > boxes.length ? ` (มีทั้งหมด ${boxes.length})` : ''), 'success');
}

// ═══════════════════════════════════════════════════════════
//  DRAG-TO-SELECT — ลากคลุมเลือกหลายไฟล์ทีเดียว + Shift+คลิกเลือกช่วง
// ═══════════════════════════════════════════════════════════
let _drag = { pending: false, active: false, anchor: 0, lastCur: 0, target: true, startY: 0, snap: null };
let _lastCheckIndex = null;

function _setCheck(i, state) {
  const cb = document.querySelector('.file-check[data-index="' + i + '"]');
  if (cb) cb.checked = state;
}
function _applyRange(a, b, state) {
  const lo = Math.min(a, b), hi = Math.max(a, b);
  for (let i = lo; i <= hi; i++) _setCheck(i, state);
}
function _restoreRange(a, b) {   // คืนค่าช่วงกลับเป็นสถานะก่อนเริ่มลาก (ตอนลากถอยหลัง)
  const lo = Math.min(a, b), hi = Math.max(a, b);
  for (let i = lo; i <= hi; i++) _setCheck(i, _drag.snap ? _drag.snap.has(i) : false);
}
function _rowIndexFromPoint(x, y) {
  const el = document.elementFromPoint(x, y);
  const tr = (el && el.closest) ? el.closest('tr[data-row]') : null;
  return tr ? parseInt(tr.dataset.row) : null;
}

function initDragSelect() {
  document.addEventListener('mousedown', (e) => {
    if (e.button !== 0) return;
    const tr = e.target.closest && e.target.closest('tr[data-row]');
    if (!tr) return;
    // ปล่อยให้ช่องติ๊ก / ปุ่ม action ทำงานปกติ (ไม่เริ่มลากจากตรงนั้น)
    if (e.target.closest('.file-actions') || e.target.closest('input, button, a, select')) return;
    _drag.pending = true;
    _drag.active = false;
    _drag.anchor = parseInt(tr.dataset.row);
    _drag.startY = e.clientY;
    e.preventDefault();   // กันการลากเลือกข้อความ (dblclick เปิดโฟลเดอร์ยังทำงาน)
  });

  document.addEventListener('mousemove', (e) => {
    if (!_drag.pending) return;
    if (!_drag.active) {
      if (Math.abs(e.clientY - _drag.startY) < 4) return;   // ต้องขยับเมาส์ก่อนถึงเริ่มลาก
      _drag.active = true;
      _drag.snap = new Set();
      document.querySelectorAll('.file-check:checked').forEach(cb => _drag.snap.add(parseInt(cb.dataset.index)));
      _drag.target = !_drag.snap.has(_drag.anchor);   // เริ่มบนแถวที่ยังไม่ติ๊ก=เลือก, ติ๊กอยู่=ยกเลิก
      _drag.lastCur = _drag.anchor;
      document.body.classList.add('no-select');
      _setCheck(_drag.anchor, _drag.target);
      scheduleSelCount();
    }
    const cur = _rowIndexFromPoint(e.clientX, e.clientY);
    if (cur == null || cur === _drag.lastCur) return;
    _restoreRange(_drag.anchor, _drag.lastCur);     // ล้างช่วงเดิม
    _applyRange(_drag.anchor, cur, _drag.target);    // ทาช่วงใหม่
    _drag.lastCur = cur;
    scheduleSelCount();
  });

  document.addEventListener('mouseup', () => {
    if (_drag.active) _lastCheckIndex = _drag.lastCur;
    _drag.pending = false;
    _drag.active = false;
    _drag.snap = null;
    document.body.classList.remove('no-select');
    updateSelectedCount();
  });

  // Shift+คลิกที่ช่องติ๊ก = เลือกต่อเนื่องจากอันที่ติ๊กล่าสุด
  document.addEventListener('click', (e) => {
    const cb = e.target.closest && e.target.closest('.file-check');
    if (!cb) return;
    const idx = parseInt(cb.dataset.index);
    if (e.shiftKey && _lastCheckIndex != null) _applyRange(_lastCheckIndex, idx, cb.checked);
    _lastCheckIndex = idx;
    updateSelectedCount();
  });
}

function getSelectedFiles() {
  const sel = [];
  document.querySelectorAll('.file-check:checked').forEach(cb => {
    const f = currentFiles[parseInt(cb.dataset.index)];
    if (f) sel.push(f);
  });
  return sel;
}

function deleteSelected() {
  const sel = getSelectedFiles();
  if (!sel.length) { toast('ยังไม่ได้เลือกไฟล์', 'info'); return; }
  if (!confirm(`ต้องการลบ ${sel.length} รายการที่เลือกจริงหรือไม่?\n\n⚠️ การลบไม่สามารถกู้คืนได้`)) return;

  const paths = sel.map(f => f.full_path);
  toast(`กำลังลบ ${paths.length} รายการ...`, 'info');

  // ส่งคำสั่งเดียว ให้ agent ลบทั้งหมดในเครื่อง (เร็วกว่าลบทีละไฟล์มาก)
  socket.once('request_sent', (data) => {
    socket.on('response_' + data.request_id, (resp) => {
      socket.off('response_' + data.request_id);
      if (resp.error) {
        toast('ลบล้มเหลว: ' + resp.error, 'error');
      } else {
        let msg = `ลบแล้ว ${resp.deleted} รายการ`;
        if (resp.failed) {
          msg += `, ล้มเหลว ${resp.failed}`;
          if (resp.errors && resp.errors.length) msg += ' — ' + resp.errors[0];
        }
        toast(msg, resp.failed ? 'error' : 'success');
        loadDir(currentPath);
      }
    });
  });
  socket.emit('request_delete_many', { agent_id: currentAgent, paths: paths });
}

// ดึง bytes ของไฟล์เดียว (ใช้สำหรับรวมเป็น zip) - เรียกทีละไฟล์เท่านั้น
function fetchFileBytes(filePath) {
  return new Promise((resolve, reject) => {
    socket.once('request_sent', (data) => {
      const rid = data.request_id;
      let chunks = [];
      const onChunk = (chunk) => {
        if (chunk.error) { socket.off('file_chunk_' + rid, onChunk); reject(new Error(chunk.error)); return; }
        chunks.push(chunk.data);
        if (chunk.is_last) {
          socket.off('file_chunk_' + rid, onChunk);
          const bin = atob(chunks.join(''));
          const arr = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
          resolve(arr);
        }
      };
      socket.on('file_chunk_' + rid, onChunk);
      socket.once('response_' + rid, (resp) => {
        if (resp.error) { socket.off('file_chunk_' + rid, onChunk); reject(new Error(resp.error)); }
      });
    });
    socket.emit('request_download', { agent_id: currentAgent, path: filePath });
  });
}

async function downloadSelected() {
  const all = getSelectedFiles();
  const files = all.filter(f => !f.is_dir);
  const skippedDirs = all.length - files.length;
  if (!files.length) { toast('เลือกไฟล์ (ไม่ใช่โฟลเดอร์) ที่จะดาวน์โหลดก่อน', 'info'); return; }

  // ถ้ามีไฟล์เดียว → โหลดไฟล์นั้นตรงๆ ไม่ต้องห่อ zip
  if (files.length === 1) { downloadFile(files[0].full_path, files[0].name); return; }

  if (typeof JSZip === 'undefined') {
    toast('โหลดตัวบีบอัด (JSZip) ไม่ได้ - ดาวน์โหลดแยกไฟล์แทน', 'error');
    files.forEach(f => downloadFile(f.full_path, f.name));
    return;
  }

  toast(`กำลังรวม ${files.length} ไฟล์เป็น zip...`, 'info');
  const zip = new JSZip();
  let ok = 0, fail = 0;
  for (const f of files) {
    try {
      zip.file(f.name, await fetchFileBytes(f.full_path));
      ok++;
    } catch (e) {
      fail++;
    }
  }
  if (!ok) { toast('ดึงไฟล์ไม่สำเร็จ', 'error'); return; }

  const folderName = (currentPath.split(/[\\\/]/).filter(Boolean).pop() || 'download').replace(/[:*?"<>|]/g, '_');
  const blob = await zip.generateAsync({ type: 'blob' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = folderName + '.zip';
  a.click();
  URL.revokeObjectURL(url);
  toast(`ดาวน์โหลด ${folderName}.zip สำเร็จ (${ok} ไฟล์` + (fail ? `, พลาด ${fail}` : '') + (skippedDirs ? `, ข้ามโฟลเดอร์ ${skippedDirs}` : '') + ')', fail ? 'error' : 'success');
}

// Delete
function deleteFile(filePath, fileName) {
  if (!confirm(`ต้องการลบ "${fileName}" จริงหรือไม่?\n\n⚠️ การลบไม่สามารถกู้คืนได้`)) return;

  socket.once('request_sent', (data) => {
    socket.on('response_' + data.request_id, (resp) => {
      socket.off('response_' + data.request_id);
      if (resp.error) {
        toast('ลบล้มเหลว: ' + resp.error, 'error');
      } else {
        toast('ลบ ' + fileName + ' สำเร็จ', 'success');
        loadDir(currentPath);
      }
    });
  });

  socket.emit('request_delete', { agent_id: currentAgent, path: filePath });
}

// Rename
function startRename(filePath, fileName) {
  renameTarget = filePath;
  document.getElementById('renameInput').value = fileName;
  document.getElementById('renameModal').classList.add('show');
  setTimeout(() => document.getElementById('renameInput').focus(), 100);
}

function confirmRename() {
  const newName = document.getElementById('renameInput').value.trim();
  if (!newName) return;

  socket.once('request_sent', (data) => {
    socket.on('response_' + data.request_id, (resp) => {
      socket.off('response_' + data.request_id);
      if (resp.error) {
        toast('เปลี่ยนชื่อล้มเหลว: ' + resp.error, 'error');
      } else {
        toast('เปลี่ยนชื่อสำเร็จ', 'success');
        loadDir(currentPath);
      }
    });
  });

  socket.emit('request_rename', { agent_id: currentAgent, old_path: renameTarget, new_name: newName });
  closeModal('renameModal');
}

// Upload
function openUpload() {
  document.getElementById('uploadList').innerHTML = '';
  document.getElementById('uploadModal').classList.add('show');
}

function handleUpload(files) {
  const listEl = document.getElementById('uploadList');

  Array.from(files).forEach(file => {
    if (file.size > __MAX_UPLOAD_MB__ * 1024 * 1024) {
      toast(file.name + ' ใหญ่เกิน __MAX_UPLOAD_MB__MB', 'error');
      return;
    }

    const itemId = 'up_' + Math.random().toString(36).substr(2, 6);
    listEl.innerHTML += `
      <div id="${itemId}" style="margin-bottom:8px">
        <div style="display:flex; justify-content:space-between; font-size:13px">
          <span>📎 ${escHtml(file.name)}</span>
          <span class="file-size">${formatSize(file.size)}</span>
        </div>
        <div class="progress-bar"><div class="progress-fill" style="width:0%"></div></div>
      </div>
    `;

    const reader = new FileReader();
    reader.onload = (e) => {
      const base64 = e.target.result.split(',')[1];

      // Calculate dest path
      const destPath = currentPath
        ? currentPath + (currentPath.includes('/') ? '/' : '\\') + file.name
        : file.name;

      // ── อัปโหลดแบบแบ่ง chunk (512KB, หารด้วย 4 ลงตัว = base64 aligned) ──
      const CHUNK = 512 * 1024;
      const total = Math.ceil(base64.length / CHUNK) || 1;

      const onReady = (info) => {
        if (info.upload_id !== itemId) return;   // ไม่ใช่ของไฟล์นี้
        socket.off('upload_ready', onReady);
        const rid = info.request_id;

        socket.on('response_' + rid, (resp) => {
          socket.off('response_' + rid);
          const el = document.getElementById(itemId);
          if (resp.error) {
            if (el) el.querySelector('.progress-fill').style.background = 'var(--danger)';
            toast('อัปโหลด ' + file.name + ' ล้มเหลว: ' + resp.error, 'error');
          } else {
            if (el) el.querySelector('.progress-fill').style.width = '100%';
            if (resp.extracted) {
              toast('อัปโหลด + แตกไฟล์ ' + file.name + ' สำเร็จ!', 'success');
            } else if (resp.extract_error) {
              toast('อัปโหลดสำเร็จ แต่แตก zip ไม่ได้: ' + resp.extract_error, 'error');
            } else {
              toast('อัปโหลด ' + file.name + ' สำเร็จ!', 'success');
            }
            loadDir(currentPath);
          }
        });

        // ส่ง chunk ทีละก้อน
        for (let i = 0; i < total; i++) {
          const chunk = base64.slice(i * CHUNK, (i + 1) * CHUNK);
          socket.emit('request_upload_chunk', {
            agent_id: currentAgent,
            request_id: rid,
            data: chunk,
            is_last: (i === total - 1),
          });
          const el = document.getElementById(itemId);
          if (el) el.querySelector('.progress-fill').style.width = Math.min(Math.round(((i + 1) / total) * 100), 99) + '%';
        }
      };

      socket.on('upload_ready', onReady);
      socket.emit('request_upload_start', {
        agent_id: currentAgent,
        upload_id: itemId,
        dest_path: destPath,
        filename: file.name,
        file_size: file.size,
      });
    };
    reader.readAsDataURL(file);
  });
}

// ═══════════════════════════════════════════════════════════
//  TRANSFER — ย้าย/คัดลอกไฟล์ ข้ามเครื่อง (เครื่อง 1 → เครื่อง 2)
//  หลักการ: ดึงไฟล์จากเครื่องต้นทาง → ส่งขึ้นเครื่องปลายทาง
//           (ปลายทาง resolve โฟลเดอร์เองจาก base_match/subpath) → ลบต้นทาง (ถ้าเลือกย้าย)
// ═══════════════════════════════════════════════════════════
let _txFiles = [];      // ไฟล์ที่เลือกไว้ย้าย
let _txSource = null;   // agent_id ต้นทาง
let _txBusy = false;
let _txCancel = false;  // ตั้ง true เพื่อหยุดกลางคัน
let _txDone = 0, _txTotal = 0;  // ความคืบหน้าปัจจุบัน (ใช้ในข้อความเตือน)

function txAgentLabel(agentId) {
  const a = (agentsData || []).find(x => x.agent_id === agentId);
  return a ? (a.name || a.hostname || a.agent_id) : agentId;
}

// โฟลเดอร์โปรเจกต์ (allowed_path) ที่ครอบ currentPath อยู่
function currentProjectRoot() {
  const agent = agentsData.find(a => a.agent_id === currentAgent);
  const allowed = (agent && agent.allowed_paths) || [];
  return allowed.find(p => sameRoot(currentPath, p)) || null;
}

function openTransfer() {
  const files = getSelectedFiles().filter(f => !f.is_dir);
  if (!files.length) { toast('เลือกไฟล์ (ไม่ใช่โฟลเดอร์) ที่จะย้ายก่อน', 'info'); return; }

  const others = (agentsData || []).filter(a => a.agent_id !== currentAgent);
  if (!others.length) { toast('ไม่มีเครื่องปลายทางอื่นที่ออนไลน์', 'error'); return; }

  _txFiles = files;
  _txSource = currentAgent;

  // เดาโฟลเดอร์ปลายทางจากตำแหน่งปัจจุบัน → base_match (ชื่อโปรเจกต์) + subpath (โฟลเดอร์ย่อย)
  const root = currentProjectRoot();
  const baseMatch = root ? baseName(root) : '';
  let subpath = '';
  if (root) {
    const np = currentPath.replace(/\\/g, '/');
    const nr = root.replace(/\\/g, '/');
    subpath = np.slice(nr.length).replace(/^\/+/, '');
  }

  document.getElementById('transferSummary').innerHTML =
    `จะส่ง <b>${files.length}</b> ไฟล์ จากเครื่อง <b>${escHtml(txAgentLabel(currentAgent))}</b> ไปเครื่องที่เลือก`;
  document.getElementById('transferDest').innerHTML =
    others.map(a => `<option value="${escAttr(a.agent_id)}">🖥️ ${escHtml(a.name || a.hostname || a.agent_id)}</option>`).join('');
  document.getElementById('transferBase').value = baseMatch;
  document.getElementById('transferSub').value = subpath;
  document.getElementById('transferDelete').checked = true;
  document.getElementById('transferStartBtn').textContent = '🚀 เริ่มย้าย';
  document.getElementById('transferStartBtn').disabled = false;
  document.getElementById('transferProgress').innerHTML = '';
  document.getElementById('transferStatus').style.display = 'none';
  document.getElementById('transferCloseBtn').textContent = 'ปิด';
  _txCancel = false;
  document.getElementById('transferModal').classList.add('show');
}

// ปุ่มมุมซ้ายล่าง: ระหว่างย้าย = หยุด (เตือนก่อน), ตอนไม่ย้าย = ปิดหน้าต่าง
function transferCloseOrCancel() {
  if (_txBusy) {
    if (!confirm(`⏳ กำลังย้ายไฟล์อยู่ (${_txDone}/${_txTotal})\n\nต้องการหยุดการย้ายหรือไม่?\n(ไฟล์ที่ย้ายไปแล้วจะไม่ถูกยกเลิก)`)) return;
    _txCancel = true;
    document.getElementById('transferCloseBtn').textContent = '⏳ กำลังหยุด...';
    return;
  }
  closeModal('transferModal');
}

// Uint8Array → base64 (ทำเป็นก้อนกัน call stack ล้นตอนไฟล์ใหญ่)
function bytesToBase64(bytes) {
  let bin = '';
  const CH = 0x8000;
  for (let i = 0; i < bytes.length; i += CH) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CH));
  }
  return btoa(bin);
}

// ── ถอด base64 หนึ่ง chunk เป็น bytes ──
function b64ToBytes(b64) {
  const bin = atob(b64 || '');
  const arr = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
  return arr;
}
// ── ต่อ Uint8Array หลายก้อนเป็นก้อนเดียว ──
function concatBytes(parts) {
  let total = 0;
  for (const p of parts) total += p.length;
  const out = new Uint8Array(total);
  let at = 0;
  for (const p of parts) { out.set(p, at); at += p.length; }
  return out;
}

// ดึง bytes ของไฟล์จากเครื่องที่ระบุ (เรียกทีละไฟล์เท่านั้น)
function fetchFileBytesFrom(agentId, filePath) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (fn, val) => { if (!settled) { settled = true; fn(val); } };
    const onSent = (data) => {
      const rid = data.request_id;
      let chunks = [];
      const onChunk = (chunk) => {
        if (chunk.error) { socket.off('file_chunk_' + rid, onChunk); finish(reject, new Error(chunk.error)); return; }
        // ต้องถอด base64 ทีละ chunk — ห้าม join ก่อน เพราะ CHUNK_SIZE (512KB) ไม่หารด้วย 3 ลงตัว
        // แต่ละ chunk เลยมี '=' ปิดท้าย พอต่อกันจะกลายเป็น base64 ที่มี '=' อยู่กลาง = atob พัง
        try {
          chunks.push(b64ToBytes(chunk.data));
        } catch (e) {
          socket.off('file_chunk_' + rid, onChunk);
          finish(reject, new Error('ถอดรหัสไฟล์ไม่ได้: ' + (e.message || e)));
          return;
        }
        if (chunk.is_last) {
          socket.off('file_chunk_' + rid, onChunk);
          finish(resolve, concatBytes(chunks));
        }
      };
      socket.on('file_chunk_' + rid, onChunk);
      socket.once('response_' + rid, (resp) => {
        if (resp && resp.error) { socket.off('file_chunk_' + rid, onChunk); finish(reject, new Error(resp.error)); }
      });
    };
    socket.once('request_sent', onSent);
    setTimeout(() => { socket.off('request_sent', onSent); finish(reject, new Error('หมดเวลาดึงไฟล์จากต้นทาง')); }, 120000);
    socket.emit('request_download', { agent_id: agentId, path: filePath });
  });
}

// ส่ง base64 ขึ้นเครื่องปลายทาง (ให้ agent resolve โฟลเดอร์เองจาก base_match/subpath)
function uploadBase64ToAgent(agentId, opts) {
  return new Promise((resolve, reject) => {
    const uploadId = 'tx_' + Math.random().toString(36).slice(2, 8);
    const CHUNK = 512 * 1024;
    const b64 = opts.base64;
    const total = Math.ceil(b64.length / CHUNK) || 1;
    let settled = false;
    const onReady = (info) => {
      if (info.upload_id !== uploadId) return;
      socket.off('upload_ready', onReady);
      const rid = info.request_id;
      socket.once('response_' + rid, (resp) => {
        settled = true;
        if (resp && resp.error) reject(new Error(resp.error));
        else resolve(resp);
      });
      for (let i = 0; i < total; i++) {
        socket.emit('request_upload_chunk', {
          agent_id: agentId,
          request_id: rid,
          data: b64.slice(i * CHUNK, (i + 1) * CHUNK),
          is_last: (i === total - 1),
        });
      }
    };
    socket.on('upload_ready', onReady);
    const startMsg = {
      agent_id: agentId,
      upload_id: uploadId,
      dest_path: opts.filename,          // fallback; ถ้ามี base_match/subpath ปลายทางจะ override
      filename: opts.filename,
      file_size: opts.fileSize,
    };
    if (opts.baseMatch) startMsg.base_match = opts.baseMatch;
    if (opts.subpath != null && opts.subpath !== '') startMsg.subpath = opts.subpath;
    socket.emit('request_upload_start', startMsg);
    setTimeout(() => {
      if (!settled) { socket.off('upload_ready', onReady); reject(new Error('หมดเวลา (ปลายทางไม่ตอบ)')); }
    }, 120000);
  });
}

// ลบไฟล์เดียวในเครื่องที่ระบุ (คืน resp เสมอ ไม่ throw เพื่อไม่ให้ลูปสะดุด)
function deleteFileOn(agentId, filePath) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v); } };
    const onSent = (data) => {
      socket.once('response_' + data.request_id, (resp) => done(resp || {}));
    };
    socket.once('request_sent', onSent);
    setTimeout(() => { socket.off('request_sent', onSent); done({ error: 'หมดเวลาลบต้นทาง' }); }, 30000);
    socket.emit('request_delete', { agent_id: agentId, path: filePath });
  });
}

async function startTransfer() {
  if (_txBusy) return;
  const destAgent = document.getElementById('transferDest').value;
  const baseMatch = document.getElementById('transferBase').value.trim();
  const subpath = document.getElementById('transferSub').value.trim();
  const deleteSource = document.getElementById('transferDelete').checked;

  if (!destAgent) { toast('เลือกเครื่องปลายทางก่อน', 'info'); return; }
  if (destAgent === _txSource) { toast('ต้นทางกับปลายทางเป็นเครื่องเดียวกัน', 'error'); return; }
  if (!baseMatch && !subpath) {
    if (!confirm('ไม่ได้ระบุโฟลเดอร์ปลายทาง — ไฟล์จะไปที่ Desktop ของเครื่องปลายทาง\nต้องการดำเนินการต่อหรือไม่?')) return;
  }

  _txBusy = true;
  _txCancel = false;
  const verb = deleteSource ? 'ย้าย' : 'คัดลอก';
  const startBtn = document.getElementById('transferStartBtn');
  const closeBtn = document.getElementById('transferCloseBtn');
  startBtn.disabled = true;
  startBtn.textContent = '⏳ กำลัง' + verb + '...';
  closeBtn.textContent = '⏹️ หยุด';

  const statusWrap = document.getElementById('transferStatus');
  const statusText = document.getElementById('txStatusText');
  const statusCount = document.getElementById('txStatusCount');
  const statusBar = document.getElementById('txStatusBar');
  const statusCur = document.getElementById('txStatusCur');
  const logEl = document.getElementById('transferProgress');
  statusWrap.style.display = 'block';
  statusBar.style.background = '';
  logEl.innerHTML = '';

  const N = _txFiles.length;
  _txTotal = N; _txDone = 0;
  const logLines = [];
  const addLog = (html) => {
    logLines.push(html);
    if (logLines.length > 40) logLines.shift();   // เก็บแค่ ~40 บรรทัดล่าสุด (กันรก/หน่วงตอนไฟล์เยอะ)
    logEl.innerHTML = logLines.join('');
    logEl.scrollTop = logEl.scrollHeight;
  };
  const updateStatus = (done, curName) => {
    _txDone = done;
    const pct = N ? Math.round((done / N) * 100) : 100;
    statusBar.style.width = pct + '%';
    statusText.textContent = `⏳ กำลัง${verb} ${done}/${N} (${pct}%)`;
    statusCount.innerHTML = `<span style="color:#22c55e">✅ ${ok}</span>` + (fail ? ` · <span style="color:var(--danger)">❌ ${fail}</span>` : '');
    statusCur.textContent = curName ? ('กำลังทำ: ' + curName) : '';
  };

  let ok = 0, fail = 0;
  updateStatus(0, '');
  for (let i = 0; i < N; i++) {
    if (_txCancel) { addLog('<div style="color:#f59e0b">⏹️ หยุดโดยผู้ใช้</div>'); break; }
    const f = _txFiles[i];
    updateStatus(i, f.name);
    try {
      const bytes = await fetchFileBytesFrom(_txSource, f.full_path);
      await uploadBase64ToAgent(destAgent, {
        filename: f.name, base64: bytesToBase64(bytes), fileSize: bytes.length,
        baseMatch: baseMatch, subpath: subpath,
      });
      if (deleteSource) {
        const dresp = await deleteFileOn(_txSource, f.full_path);
        if (dresp && dresp.error) {
          addLog(`<div style="color:#f59e0b">⚠️ ${escHtml(f.name)} — ส่งแล้วแต่ลบต้นทางไม่ได้</div>`);
          ok++; updateStatus(i + 1, ''); continue;
        }
      }
      ok++;
      if (i < 3 || (i + 1) % 20 === 0) addLog(`<div style="color:#22c55e">✅ ${escHtml(f.name)}</div>`);  // log เป็นช่วง กันรก
    } catch (e) {
      fail++;
      addLog(`<div style="color:var(--danger)">❌ ${escHtml(f.name)} — ${escHtml(e.message || 'ล้มเหลว')}</div>`);
    }
    updateStatus(i + 1, '');
  }

  const done = ok + fail;
  _txBusy = false;
  _txCancel = false;
  startBtn.disabled = false;
  startBtn.textContent = '🚀 เริ่ม' + verb;
  closeBtn.textContent = 'ปิด';
  statusBar.style.width = '100%';
  statusBar.style.background = fail ? 'var(--danger)' : 'var(--success)';
  statusText.textContent = (done < N ? `⏹️ หยุดแล้ว — ${verb}ไป ${done}/${N}` : `✅ ${verb}เสร็จ ${ok}/${N}`);
  addLog(`<div style="font-weight:700; margin-top:8px; color:var(--text-primary)">สรุป: สำเร็จ ${ok}` + (fail ? `, ล้มเหลว ${fail}` : '') + (done < N ? `, ยังไม่ทำ ${N - done}` : '') + `</div>`);
  toast(`${verb}เสร็จ: สำเร็จ ${ok}` + (fail ? `, ล้มเหลว ${fail}` : ''), fail ? 'error' : 'success');
  if (deleteSource && ok) loadDir(currentPath);   // รีเฟรชต้นทาง (ตัวนับไฟล์อัปเดตตาม)
}

// ═══════════════════════════════════════════════════════════
//  UTILITIES
// ═══════════════════════════════════════════════════════════
function formatSize(bytes) {
  if (!bytes || bytes === 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.floor(Math.log(bytes) / Math.log(1024));
  return (bytes / Math.pow(1024, i)).toFixed(i > 0 ? 1 : 0) + ' ' + units[i];
}

function getFileIcon(name) {
  const ext = (name.split('.').pop() || '').toLowerCase();
  const icons = {
    pdf: '📕', doc: '📘', docx: '📘', xls: '📗', xlsx: '📗', ppt: '📙', pptx: '📙',
    jpg: '🖼️', jpeg: '🖼️', png: '🖼️', gif: '🖼️', bmp: '🖼️', svg: '🖼️', webp: '🖼️',
    mp4: '🎬', avi: '🎬', mkv: '🎬', mov: '🎬', mp3: '🎵', wav: '🎵', flac: '🎵',
    zip: '📦', rar: '📦', '7z': '📦', tar: '📦', gz: '📦',
    py: '🐍', js: '📜', html: '🌐', css: '🎨', json: '📋',
    exe: '⚙️', msi: '⚙️', bat: '⚙️', cmd: '⚙️',
    txt: '📄', log: '📄', csv: '📊', sql: '🗃️', db: '🗃️',
  };
  return icons[ext] || '📄';
}

function showLoading(message = 'กำลังโหลด...') {
  document.getElementById('contentArea').innerHTML = `<div class="loading" role="status" aria-live="polite"><div class="spinner"></div>${escHtml(message)}</div>`;
}
function showEmpty(msg) {
  document.getElementById('contentArea').innerHTML = `<div class="empty-state"><div class="icon">⚠️</div><h3>${escHtml(msg)}</h3></div>`;
}

function toast(msg, type = 'info') {
  const icons = { success: '✅', error: '❌', info: 'ℹ️' };
  const el = document.createElement('div');
  el.className = `toast toast-${type}`;
  el.innerHTML = `${icons[type] || ''} ${escHtml(msg)}`;
  document.getElementById('toasts').appendChild(el);
  setTimeout(() => el.remove(), 4000);
}

function closeModal(id) {
  document.getElementById(id).classList.remove('show');
}

function escHtml(s) {
  const d = document.createElement('div');
  d.textContent = s || '';
  return d.innerHTML;
}
function escAttr(s) {
  return (s || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '\\"');
}

// ── DRAG & DROP ──
document.addEventListener('DOMContentLoaded', () => {
  initSocket();
  initDragSelect();

  const zone = document.getElementById('uploadZone');
  zone.addEventListener('dragover', (e) => { e.preventDefault(); zone.classList.add('dragover'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('dragover'));
  zone.addEventListener('drop', (e) => {
    e.preventDefault();
    zone.classList.remove('dragover');
    handleUpload(e.dataTransfer.files);
  });

  document.getElementById('fileInput').addEventListener('change', (e) => {
    handleUpload(e.target.files);
    e.target.value = '';
  });

  // Enter key for rename
  document.getElementById('renameInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') confirmRename();
    if (e.key === 'Escape') closeModal('renameModal');
  });

  // Close modal on overlay click (แต่ถ้ากำลังย้ายไฟล์อยู่ ให้เตือน ไม่ปิด)
  document.querySelectorAll('.modal-overlay').forEach(m => {
    m.addEventListener('click', (e) => {
      if (e.target !== m) return;
      if (m.id === 'transferModal' && _txBusy) {
        alert(`⏳ กำลังย้ายไฟล์อยู่ (${_txDone}/${_txTotal})\n\nกรุณารอจนเสร็จ หรือกดปุ่ม "หยุด" เพื่อยกเลิกก่อน`);
        return;   // ไม่ปิดหน้าต่างระหว่างย้าย
      }
      m.classList.remove('show');
    });
  });
});
</script>
</body>
</html>
"""

# ═══════════════════════════════════════════════════════════
#  RUN
# ═══════════════════════════════════════════════════════════
def _startup_cleanup():
    """กวาดไฟล์ชั่วคราวที่ค้างจากรอบก่อน — รันทุกครั้งที่ server เริ่ม

    _exports/_balance ถูกอ้างด้วยตัวแปรในแรม พอ restart แล้วของเดิมไม่มีใครลบ
    สะสมจนดิสก์เต็ม แล้วการโหลดไฟล์จะพังด้วย [Errno 28] No space left on device
    """
    os.makedirs(EXPORT_DIR, exist_ok=True)
    os.makedirs(BALANCE_DIR, exist_ok=True)
    before = _free_mb(EXPORT_DIR)
    _export_cleanup(keep=0)
    _balance_cleanup(max_age=3600)   # ไฟล์แบ่งที่เพิ่งพักไว้ยังมีสิทธิ์ถูกไปรับ อย่าลบทิ้ง
    after = _free_mb(EXPORT_DIR)
    logger.info(f"🧹 เริ่มระบบ: ล้างไฟล์ชั่วคราวค้างแล้ว · ว่าง {after} MB"
                + (f" (เพิ่มจาก {before} MB)" if before is not None and after is not None and after > before else ""))
    if after is not None and after < 2000:
        logger.warning(f"⚠️ เนื้อที่ว่างเหลือน้อย ({after} MB) — การโหลดไฟล์ก้อนใหญ่อาจล้มเหลว")


_startup_cleanup()

if __name__ == "__main__":
    logger.info("=" * 55)
    logger.info("  Remote File Manager - Server")
    logger.info(f"  http://localhost:{SERVER_PORT}")
    logger.info(f"  Agent Secret: {AGENT_SECRET}")
    logger.info("=" * 55)
    socketio.run(app, host="0.0.0.0", port=SERVER_PORT, debug=False, allow_unsafe_werkzeug=True)
