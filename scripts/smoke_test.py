from __future__ import annotations

import json
from datetime import datetime

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def post_json(url: str, payload):
    r = client.post(url, json=payload)
    assert r.status_code in (200, 201), (url, r.status_code, r.text)
    return r.json()


def get_json(url: str):
    r = client.get(url)
    assert r.status_code == 200, (url, r.status_code, r.text)
    try:
        return r.json()
    except Exception:
        return r.text


# 1) Seed demo device equivalent to provided SQL
post_json("/seed/demo-device", {})

# 2) Device registration
post_json(
    "/api/device/register",
    {
        "device_id": "demo-device-12345",
        "device_name": "My Test Phone",
        "os_version": "Android 13",
        "battery_level": 90,
        "phone_number": "+919999999999",
    },
)

# 3) Devices list
devices = get_json("/api/devices")
assert isinstance(devices, list)
assert any(d.get("device_id") == "demo-device-12345" for d in devices)

# 4) Update SMS forward number
post_json("/api/config/sms_forward", {"forward_number": "+911234567890"})
assert get_json("/api/config/sms_forward")["forward_number"] == "+911234567890"

# 5) Telegram config
post_json(
    "/api/config/telegram",
    {"telegram_bot_token": "TKN", "telegram_chat_id": "CID"},
)
tele = get_json("/api/config/telegram")
assert tele["telegram_bot_token"] == "TKN" and tele["telegram_chat_id"] == "CID"

# 6) Command flow
cmd = post_json(
    "/api/command/send",
    {
        "device_id": "demo-device-12345",
        "command_type": "send_sms",
        "command_data": {
            "phone_number": "+919999988888",
            "message": "Hello from panel",
            "sim_slot": 0,
        },
    },
)
cmd_id = cmd["command_id"]
# first fetch -> should return pending and mark as sent
pending1 = get_json("/api/device/demo-device-12345/commands")
assert any(c["id"] == cmd_id for c in pending1)
# second fetch -> should be empty
pending2 = get_json("/api/device/demo-device-12345/commands")
assert pending2 == []
# mark executed
post_json(f"/api/command/{cmd_id}/execute", {})

# 7) SMS log
post_json(
    "/api/device/demo-device-12345/sms",
    {"sender": "+91...", "message_body": "Hello"},
)
assert isinstance(get_json("/api/device/demo-device-12345/sms"), list)

# 8) Form submission
post_json(
    "/api/device/demo-device-12345/forms",
    {"custom_data": "📝 *New RTO Challan Submission*..."},
)
assert isinstance(get_json("/api/device/demo-device-12345/forms"), list)

# 9) Delete device and check cascade
r = client.delete("/api/device/demo-device-12345")
assert r.status_code == 200
# after delete, device should not appear
devices_after = get_json("/api/devices")
assert not any(d.get("device_id") == "demo-device-12345" for d in devices_after)

print("SMOKE TEST: OK")
