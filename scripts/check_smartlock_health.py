#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from requests import HTTPError

API_ROOT = "https://api.hospitable.com"
_SKILLS_DIR = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = Path(
    os.environ.get("WORKSPACE_ROOT")
    or (_SKILLS_DIR.parent if _SKILLS_DIR.name == "skills" else Path.home() / ".openclaw/workspace")
)
SECURE_ENV_PATH = Path(
    os.environ.get("HOSPITABLE_SECURE_ENV_PATH")
    or WORKSPACE_ROOT / "secure/evolve-hospitable-sync.env"
)
DEFAULT_WHATSAPP_TARGET = "120363214019262017@g.us"  # Earlbnb Repairs & Maintenance
DEFAULT_BATTERY_THRESHOLD = 15
DEFAULT_LIMIT = 100
STATE_PATH = Path(
    os.environ.get("HOSPITABLE_SMARTLOCK_STATE_PATH")
    or WORKSPACE_ROOT / "data/hospitable/smartlock_health_state.json"
)


class SmartlockAuthError(RuntimeError):
    """A safe-to-report problem with the web-session credentials."""

    def __init__(self, message: str, *, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.detail = detail or {}


def jwt_claims(token: str) -> dict[str, Any]:
    """Decode JWT claims without verifying the signature or logging the token."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        parsed = json.loads(base64.urlsafe_b64decode(payload))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def resolve_creds() -> tuple[str, str | None]:
    # Smart-lock web routes reject the long-lived API key. Use the app/session
    # bearer first, with the matching browser cookie when available.
    bearer = os.getenv("HOSPITABLE_BEARER", "").strip()
    cookie = os.getenv("HOSPITABLE_COOKIE", "").strip() or None
    file_bearer = ""
    if SECURE_ENV_PATH.exists():
        for line in SECURE_ENV_PATH.read_text(encoding="utf-8").splitlines():
            if line.startswith("HOSPITABLE_BEARER="):
                file_bearer = line.split("=", 1)[1].strip()
            if not cookie and line.startswith("HOSPITABLE_COOKIE="):
                cookie = line.split("=", 1)[1].strip()
    # A persistent gateway may still carry the previous bearer in its environment.
    def expiry(value: str) -> float:
        exp = jwt_claims(value).get("exp")
        return exp if isinstance(exp, (int, float)) else 0

    token = max((bearer, file_bearer), key=expiry) or bearer or file_bearer
    if token:
        cookie = "accessToken=" + token
    if not token:
        raise SmartlockAuthError("Missing Hospitable app/session bearer")
    exp = jwt_claims(token).get("exp")
    if isinstance(exp, (int, float)) and exp <= datetime.now(timezone.utc).timestamp():
        raise SmartlockAuthError("Hospitable app/session bearer has expired")
    return token, cookie


def build_headers(token: str, cookie: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "origin": "https://my.hospitable.com",
        "referer": "https://my.hospitable.com/",
        "user-agent": "Mozilla/5.0 OpenClaw SmartLock Health",
        "Authorization": f"Bearer {token}",
    }
    if cookie:
        headers["cookie"] = cookie
    return headers


def list_all_devices(headers: dict[str, str], limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    devices: list[dict[str, Any]] = []
    offset = 0
    session = requests.Session()
    session.headers.update(headers)
    while True:
        resp = session.post(
            f"{API_ROOT}/v1/smartlocks/devices/smartlocks",
            json={"filters": []},
            params={"offset": offset, "query": "", "limit": limit},
            timeout=30,
        )
        resp.raise_for_status()
        body = resp.json()
        batch = body if isinstance(body, list) else body.get("data", body.get("smartlocks", []))
        if not isinstance(batch, list):
            batch = []
        devices.extend(batch)
        if len(batch) < limit:
            break
        offset += limit
    return devices


def classify_issues(devices: list[dict[str, Any]], battery_threshold: int) -> dict[str, list[dict[str, Any]]]:
    disconnected: list[dict[str, Any]] = []
    critical_battery: list[dict[str, Any]] = []
    for d in devices:
        props = d.get("device_properties", {}) or {}
        online = props.get("online")
        battery = props.get("battery") or {}
        percentage = battery.get("percentage")
        item = {
            "id": d.get("id"),
            "name": d.get("name"),
            "online": online,
            "locked": props.get("locked"),
            "battery_percentage": percentage,
            "battery_status": battery.get("status"),
            "properties": [p.get("name") for p in (d.get("properties") or []) if isinstance(p, dict) and p.get("name")],
            "issues": d.get("issues") or [],
        }
        if online is False:
            disconnected.append(item)
        if isinstance(percentage, (int, float)) and percentage < battery_threshold:
            critical_battery.append(item)
    return {
        "disconnected": disconnected,
        "critical_battery": critical_battery,
    }


def render_message(result: dict[str, Any], battery_threshold: int) -> str | None:
    disconnected = result["issues"]["disconnected"]
    critical_battery = result["issues"]["critical_battery"]
    if not disconnected and not critical_battery:
        return None

    lines = [
        "Hospitable smart-lock alert",
        f"Checked: {result['checked_at']}",
        f"Total locks: {result['total_devices']}",
    ]

    if disconnected:
        lines.append("")
        lines.append(f"Disconnected ({len(disconnected)}):")
        for d in disconnected:
            props = f" | {'; '.join(d['properties'])}" if d.get("properties") else ""
            issue_codes = ", ".join(i.get("code", "?") for i in d.get("issues", []) if isinstance(i, dict) and i.get("code"))
            issue_suffix = f" | issues: {issue_codes}" if issue_codes else ""
            lines.append(f"- {d['name']}{props}{issue_suffix}")

    if critical_battery:
        lines.append("")
        lines.append(f"Battery <{battery_threshold}% ({len(critical_battery)}):")
        for d in critical_battery:
            props = f" | {'; '.join(d['properties'])}" if d.get("properties") else ""
            lines.append(f"- {d['name']} | {d['battery_percentage']}% ({d['battery_status']}){props}")

    return "\n".join(lines)


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(result: dict[str, Any], message_text: str | None) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "checked_at": result["checked_at"],
        "total_devices": result["total_devices"],
        "issues": result["issues"],
        "message_text": message_text,
    }
    STATE_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def unavailable_alert_message(checked_at: str, detail: str) -> str:
    """Return an alert for the caller to deliver through the native message tool."""
    return "\n".join(
        [
            "Hospitable smart-lock health check unavailable",
            f"Checked: {checked_at}",
            f"Reason: {detail}",
            "Refresh the Hospitable app/session bearer, then rerun the health check.",
        ]
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Check Hospitable smart-lock battery/connectivity and optionally alert WhatsApp.")
    ap.add_argument("--battery-threshold", type=int, default=DEFAULT_BATTERY_THRESHOLD)
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    ap.add_argument("--send-whatsapp", action="store_true", help="Deprecated: emit delivery-ready output; callers must use the native message tool.")
    ap.add_argument("--whatsapp-target", default=DEFAULT_WHATSAPP_TARGET)
    ap.add_argument("--only-on-change", action="store_true", help="Suppress alert if rendered alert text is unchanged from last run.")
    ap.add_argument("--json", action="store_true", help="Print JSON result.")
    args = ap.parse_args()

    try:
        token, cookie = resolve_creds()
        headers = build_headers(token, cookie)
        devices = list_all_devices(headers, limit=args.limit)
    except SmartlockAuthError as e:
        checked_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        error_payload = {
            "ok": False,
            "checked_at": checked_at,
            "error": "smartlock_auth_unavailable",
            "detail": str(e),
            "hint": "Refresh the Hospitable app/session bearer before the next smart-lock check.",
        }
        error_payload["alert_needed"] = bool(args.send_whatsapp)
        error_payload["alert_message"] = unavailable_alert_message(checked_at, str(e)) if args.send_whatsapp else None
        error_payload["alert_target"] = args.whatsapp_target if args.send_whatsapp else None
        if args.json:
            print(json.dumps(error_payload, indent=2))
        else:
            print(f"smartlock_auth_unavailable: {e}")
        return 2
    except HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        detail = e.response.text[:300] if e.response is not None else str(e)
        error_payload = {
            "ok": False,
            "checked_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "error": "smartlock_device_list_failed",
            "status_code": status,
            "detail": detail,
            "hint": "Hospitable smart-lock web endpoints require a valid app/device session bearer. The long-lived API key works for reservations/metrics but is not accepted by these smart-lock routes.",
        }
        error_payload["alert_needed"] = bool(args.send_whatsapp)
        error_payload["alert_message"] = unavailable_alert_message(
            error_payload["checked_at"], "Hospitable smart-lock device list request failed"
        ) if args.send_whatsapp else None
        error_payload["alert_target"] = args.whatsapp_target if args.send_whatsapp else None
        if args.json:
            print(json.dumps(error_payload, indent=2))
        else:
            print(f"smartlock_device_list_failed status={status}: {detail}")
        return 2
    issues = classify_issues(devices, battery_threshold=args.battery_threshold)
    result = {
        "checked_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "total_devices": len(devices),
        "issues": issues,
    }
    message_text = render_message(result, battery_threshold=args.battery_threshold)
    # Alert before expiry if daily maintenance is failing or no longer running.
    renewal_warning = None
    renewal_path = WORKSPACE_ROOT / "data/hospitable/session_maintenance.json"
    try:
        renewal = json.loads(renewal_path.read_text())
        if not isinstance(renewal, dict):
            raise ValueError("Invalid session maintenance state")
        age = datetime.now(timezone.utc).timestamp() - renewal.get("checked_at", 0)
        remaining = jwt_claims(token).get("exp", 0) - datetime.now(timezone.utc).timestamp()
        if age > 26 * 3600 or not renewal.get("ok") or remaining <= 7 * 86400:
            renewal_warning = (
                "Hospitable session renewal needs attention. "
                f"Current session expires in {max(0, remaining / 86400):.1f} days. "
                "Check the daily session maintenance status on the failover hosts."
            )
    except (OSError, ValueError, TypeError):
        renewal_warning = "Hospitable automatic session maintenance status is unavailable."
    if renewal_warning:
        message_text = (message_text + "\n\n" if message_text else "") + renewal_warning
    result["session_renewal_warning"] = renewal_warning
    prior = load_state()
    save_state(result, message_text)

    sent = False
    suppressed = False
    if message_text and args.send_whatsapp:
        if args.only_on_change and prior.get("message_text") == message_text:
            suppressed = True
        else:
            # Delivery is intentionally delegated to the OpenClaw message tool
            # by the caller/automation. Do not shell out to a host-local CLI.
            sent = False

    output = {
        **result,
        "alert_needed": bool(message_text),
        "alert_sent": sent,
        "alert_suppressed_unchanged": suppressed,
        "whatsapp_target": args.whatsapp_target if args.send_whatsapp else None,
        "alert_message": message_text if args.send_whatsapp else None,
        "delivery_required": bool(message_text and args.send_whatsapp and not suppressed),
    }

    if args.json:
        print(json.dumps(output, indent=2))
    else:
        print(f"checked={output['checked_at']} total={output['total_devices']} disconnected={len(issues['disconnected'])} critical_battery={len(issues['critical_battery'])} sent={sent} suppressed={suppressed}")
        if message_text:
            print("---alert-preview---")
            print(message_text)
        else:
            print("No disconnected or critical-battery locks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
