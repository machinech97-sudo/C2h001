from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Path, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

DB_PATH = os.getenv("DATABASE_PATH", "/workspace/data.sqlite3")

app = FastAPI(title="Android Remote Management API", version="1.0.0")


# ----------------------------- Database Layer ----------------------------- #

def _dict_factory(cursor, row):
    return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = _dict_factory
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db() -> None:
    conn = get_connection()
    cur = conn.cursor()

    # 1. devices table
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT UNIQUE NOT NULL,
            device_name TEXT,
            os_version TEXT,
            phone_number TEXT,
            battery_level INTEGER,
            last_seen DATETIME NOT NULL,
            created_at DATETIME NOT NULL DEFAULT (CURRENT_TIMESTAMP)
        );
        """
    )

    # 2. commands table
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            command_type TEXT NOT NULL,
            command_data TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at DATETIME NOT NULL DEFAULT (CURRENT_TIMESTAMP)
        );
        """
    )

    # 3. sms_logs table
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS sms_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            sender TEXT NOT NULL,
            message_body TEXT NOT NULL,
            received_at DATETIME NOT NULL DEFAULT (CURRENT_TIMESTAMP)
        );
        """
    )

    # 4. form_submissions table
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS form_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            custom_data TEXT NOT NULL,
            submitted_at DATETIME NOT NULL DEFAULT (CURRENT_TIMESTAMP)
        );
        """
    )

    # 5. global_settings table
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS global_settings (
            setting_key TEXT PRIMARY KEY UNIQUE NOT NULL,
            setting_value TEXT
        );
        """
    )

    conn.commit()
    conn.close()


@app.on_event("startup")
def on_startup() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    init_db()


# ------------------------------ Pydantic DTOs ----------------------------- #

class DeviceRegisterRequest(BaseModel):
    device_id: str
    device_name: Optional[str] = None
    os_version: Optional[str] = None
    battery_level: Optional[int] = None
    phone_number: Optional[str] = None


class SMSForwardConfigRequest(BaseModel):
    forward_number: str = Field(..., alias="forward_number")


class TelegramConfigRequest(BaseModel):
    telegram_bot_token: str
    telegram_chat_id: str


class CommandData(BaseModel):
    # flexible structure, store as-is
    # Examples: {"phone_number": "...", "message": "...", "sim_slot": 0}
    def model_dump_json_text(self) -> str:
        return json.dumps(self.model_dump(exclude_none=True))


class CommandSendRequest(BaseModel):
    device_id: str
    command_type: str
    command_data: Dict[str, Any]


class SMSLogCreateRequest(BaseModel):
    sender: str
    message_body: str


class FormSubmissionCreateRequest(BaseModel):
    custom_data: str


# ------------------------------- Utilities -------------------------------- #

ISO_FMT = "%Y-%m-%d %H:%M:%S"


def now_utc_str() -> str:
    return datetime.now(timezone.utc).strftime(ISO_FMT)


def parse_dt(dt_str: str) -> datetime:
    # SQLite CURRENT_TIMESTAMP is UTC in format '%Y-%m-%d %H:%M:%S'
    # Some clients may send with timezone; we standardize here.
    try:
        return datetime.strptime(dt_str, ISO_FMT).replace(tzinfo=timezone.utc)
    except Exception:
        # Fallback: try parsing ISO 8601
        try:
            return datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        except Exception:
            return datetime.now(timezone.utc)


def compute_is_online(last_seen_str: str) -> bool:
    last_seen_dt = parse_dt(last_seen_str)
    delta = datetime.now(timezone.utc) - last_seen_dt
    return delta.total_seconds() < 20


def fetchone(cur: sqlite3.Cursor, query: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
    cur.execute(query, params)
    return cur.fetchone()


def fetchall(cur: sqlite3.Cursor, query: str, params: tuple = ()) -> List[Dict[str, Any]]:
    cur.execute(query, params)
    return cur.fetchall()


# --------------------------------- Routes --------------------------------- #

@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    conn = get_connection()
    cur = conn.cursor()
    devices = fetchall(cur, "SELECT last_seen FROM devices")
    online_count = 0
    for row in devices:
        try:
            if row.get("last_seen") and compute_is_online(row["last_seen"]):
                online_count += 1
        except Exception:
            continue
    conn.close()

    html = f"""
    <html>
      <head>
        <meta charset=\"utf-8\" />
        <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
        <title>Server Status</title>
        <style>
          body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; padding: 2rem; }}
          .card {{ max-width: 560px; margin: 0 auto; border: 1px solid #ddd; border-radius: 12px; padding: 1.5rem; box-shadow: 0 2px 10px rgba(0,0,0,0.05); }}
          .ok {{ color: #0a7a35; font-weight: 700; }}
          .muted {{ color: #666; }}
          .count {{ font-size: 2.25rem; font-weight: 800; margin: 0.5rem 0 0; }}
        </style>
      </head>
      <body>
        <div class=\"card\">
          <div class=\"ok\">Server running</div>
          <div class=\"muted\">Live devices (seen in last 20s)</div>
          <div class=\"count\">{online_count}</div>
        </div>
      </body>
    </html>
    """
    return HTMLResponse(content=html)


# Feature 1: Device registration and live status
@app.post("/api/device/register")
def device_register(payload: DeviceRegisterRequest):
    conn = get_connection()
    cur = conn.cursor()

    now = now_utc_str()
    existing = fetchone(cur, "SELECT id FROM devices WHERE device_id = ?", (payload.device_id,))

    if existing is None:
        cur.execute(
            """
            INSERT INTO devices (device_id, device_name, os_version, phone_number, battery_level, last_seen, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.device_id,
                payload.device_name,
                payload.os_version,
                payload.phone_number,
                payload.battery_level,
                now,
                now,
            ),
        )
    else:
        # Update ONLY last_seen for existing device
        cur.execute(
            "UPDATE devices SET last_seen = ? WHERE device_id = ?",
            (now, payload.device_id),
        )

    conn.commit()
    conn.close()
    return {"status": "success", "message": "Device data received."}


# Feature 2: Devices list with stable order and is_online
@app.get("/api/devices")
def list_devices():
    conn = get_connection()
    cur = conn.cursor()

    rows = fetchall(
        cur,
        """
        SELECT device_id, device_name, os_version, phone_number, battery_level, last_seen, created_at
        FROM devices
        ORDER BY datetime(created_at) ASC, created_at ASC
        """,
    )

    conn.close()

    devices: List[Dict[str, Any]] = []
    for row in rows:
        devices.append(
            {
                "device_id": row.get("device_id"),
                "device_name": row.get("device_name"),
                "os_version": row.get("os_version"),
                "phone_number": row.get("phone_number"),
                "battery_level": row.get("battery_level"),
                "is_online": compute_is_online(row.get("last_seen")),
                "created_at": row.get("created_at"),
            }
        )

    return devices


# Feature 3: Update SMS forward number (panel)
@app.post("/api/config/sms_forward")
def set_sms_forward(cfg: SMSForwardConfigRequest):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO global_settings (setting_key, setting_value) VALUES ('sms_forward_number', ?)\n         ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
        (cfg.forward_number,),
    )
    conn.commit()
    conn.close()
    return {"status": "success", "message": "Forwarding number updated successfully."}


# Feature 4: Get SMS forward number (client)
@app.get("/api/config/sms_forward")
def get_sms_forward():
    conn = get_connection()
    cur = conn.cursor()
    row = fetchone(cur, "SELECT setting_value FROM global_settings WHERE setting_key = 'sms_forward_number'")
    conn.close()
    forward_number = row.get("setting_value") if row else ""
    return {"forward_number": forward_number or ""}


# Feature 5: Telegram forwarding config
@app.post("/api/config/telegram")
def set_telegram_config(cfg: TelegramConfigRequest):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO global_settings (setting_key, setting_value) VALUES ('telegram_bot_token', ?)\n         ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
        (cfg.telegram_bot_token,),
    )
    cur.execute(
        "INSERT INTO global_settings (setting_key, setting_value) VALUES ('telegram_chat_id', ?)\n         ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
        (cfg.telegram_chat_id,),
    )
    conn.commit()
    conn.close()
    return {"status": "success", "message": "Telegram config updated successfully."}


@app.get("/api/config/telegram")
def get_telegram_config():
    conn = get_connection()
    cur = conn.cursor()
    row_token = fetchone(cur, "SELECT setting_value FROM global_settings WHERE setting_key = 'telegram_bot_token'")
    row_chat = fetchone(cur, "SELECT setting_value FROM global_settings WHERE setting_key = 'telegram_chat_id'")
    conn.close()
    return {
        "telegram_bot_token": row_token.get("setting_value") if row_token else "",
        "telegram_chat_id": row_chat.get("setting_value") if row_chat else "",
    }


# Feature 6: Send command (panel)
@app.post("/api/command/send")
def send_command(payload: CommandSendRequest):
    conn = get_connection()
    cur = conn.cursor()

    # Store command_data as JSON string
    cmd_data_text = json.dumps(payload.command_data, separators=(",", ":"))
    cur.execute(
        """
        INSERT INTO commands (device_id, command_type, command_data, status)
        VALUES (?, ?, ?, 'pending')
        """,
        (payload.device_id, payload.command_type, cmd_data_text),
    )
    conn.commit()
    cmd_id = cur.lastrowid
    conn.close()

    return {"status": "success", "command_id": cmd_id}


# Feature 3.1 fix: Client fetch pending commands and mark as sent immediately
@app.get("/api/device/{device_id}/commands")
def get_pending_commands(device_id: str = Path(..., alias="deviceId")):
    conn = get_connection()
    cur = conn.cursor()

    pending = fetchall(
        cur,
        "SELECT id, command_type, command_data FROM commands WHERE device_id = ? AND status = 'pending' ORDER BY datetime(created_at) ASC, id ASC",
        (device_id,),
    )

    # Mark as sent immediately so next poll returns empty
    if pending:
        ids = [row["id"] for row in pending]
        q_marks = ",".join(["?"] * len(ids))
        cur.execute(f"UPDATE commands SET status='sent' WHERE id IN ({q_marks})", tuple(ids))
        conn.commit()

    conn.close()

    # Return with parsed command_data as JSON object
    result = []
    for row in pending:
        try:
            data_obj = json.loads(row["command_data"]) if row.get("command_data") else {}
        except Exception:
            data_obj = {}
        result.append({"id": row["id"], "command_type": row["command_type"], "command_data": data_obj})

    return result


# Feature 3.1 step 4: Client marks command executed
@app.post("/api/command/{command_id}/execute")
def mark_command_executed(command_id: int):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("UPDATE commands SET status='executed' WHERE id = ?", (command_id,))
    if cur.rowcount == 0:
        conn.close()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Command not found")
    conn.commit()
    conn.close()
    return {"status": "success", "message": "Command marked as executed."}


# Feature 7: Form submissions
@app.post("/api/device/{device_id}/forms")
def submit_form(device_id: str, payload: FormSubmissionCreateRequest):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO form_submissions (device_id, custom_data) VALUES (?, ?)",
        (device_id, payload.custom_data),
    )
    conn.commit()
    conn.close()
    return {"status": "success"}


@app.get("/api/device/{device_id}/forms")
def list_forms(device_id: str):
    conn = get_connection()
    cur = conn.cursor()
    rows = fetchall(
        cur,
        "SELECT id, device_id, custom_data, submitted_at FROM form_submissions WHERE device_id = ? ORDER BY datetime(submitted_at) DESC, id DESC",
        (device_id,),
    )
    conn.close()
    return rows


# Feature 8: SMS logs
@app.post("/api/device/{device_id}/sms")
def log_sms(device_id: str, payload: SMSLogCreateRequest):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO sms_logs (device_id, sender, message_body) VALUES (?, ?, ?)",
        (device_id, payload.sender, payload.message_body),
    )
    conn.commit()
    conn.close()
    return {"status": "success"}


@app.get("/api/device/{device_id}/sms")
def list_sms(device_id: str):
    conn = get_connection()
    cur = conn.cursor()
    rows = fetchall(
        cur,
        "SELECT id, device_id, sender, message_body, received_at FROM sms_logs WHERE device_id = ? ORDER BY datetime(received_at) DESC, id DESC",
        (device_id,),
    )
    conn.close()
    return rows


# New Feature 2: DELETE endpoints
@app.delete("/api/device/{device_id}")
def delete_device(device_id: str):
    conn = get_connection()
    cur = conn.cursor()
    # Delete child data first as required
    cur.execute("DELETE FROM sms_logs WHERE device_id = ?", (device_id,))
    cur.execute("DELETE FROM form_submissions WHERE device_id = ?", (device_id,))
    cur.execute("DELETE FROM devices WHERE device_id = ?", (device_id,))
    deleted = cur.rowcount
    conn.commit()
    conn.close()
    if deleted == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    return {"status": "success"}


@app.delete("/api/sms/{sms_id}")
def delete_sms(sms_id: int):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM sms_logs WHERE id = ?", (sms_id,))
    deleted = cur.rowcount
    conn.commit()
    conn.close()
    if deleted == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SMS not found")
    return {"status": "success"}


# ----------------------------- Utility Endpoints -------------------------- #

@app.post("/seed/demo-device")
def seed_demo_device():
    conn = get_connection()
    cur = conn.cursor()
    now = now_utc_str()
    cur.execute(
        """
        INSERT INTO devices (device_id, device_name, os_version, phone_number, battery_level, last_seen, created_at)
        VALUES ('demo-device-12345', 'My Test Phone', 'Android 13', '+919999999999', 90, ?, ?)
        ON CONFLICT(device_id) DO UPDATE SET last_seen=excluded.last_seen
        """,
        (now, now),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


# Entry point for running via `python -m app.main`
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
