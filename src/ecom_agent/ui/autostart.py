"""Keep the approval dashboard running on a Mac, so the iPhone can reach it any time.

`ecom-agent ui --autostart on` writes a per-user LaunchAgent that starts the
dashboard (phone mode) at login, restarts it if it stops, and keeps the Mac
from idle-sleeping while it runs. `--autostart off` removes it.
`ecom-agent ui --link` prints the iPhone links (home Wi-Fi and Tailscale).
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from ..marketplace.config import STATE_DIR

LABEL = "com.ecomagent.dashboard"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
TAILSCALE_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def plist_dict(port: int = 8765, python: str | None = None) -> dict:
    log = str(STATE_DIR / "dashboard.log")
    return {
        "Label": LABEL,
        # caffeinate -i: no idle sleep while the dashboard runs
        "ProgramArguments": ["/usr/bin/caffeinate", "-i", python or sys.executable, "-m", "ecom_agent.cli",
                             "ui", "--phone", "--no-browser", "--port", str(port)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},  # write the log as it happens
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def _launchctl(*args: str) -> None:
    subprocess.run(["launchctl", *args], check=False, capture_output=True)


def turn_on(port: int = 8765) -> str:
    if sys.platform != "darwin":
        raise RuntimeError("auto-start is set up for macOS only")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", domain, str(PLIST))  # replace any older copy
    PLIST.write_bytes(plistlib.dumps(plist_dict(port)))
    _launchctl("bootstrap", domain, str(PLIST))
    return f"Auto-start is on. The dashboard runs whenever you're logged in (log: {STATE_DIR / 'dashboard.log'})."


def turn_off() -> str:
    _launchctl("bootout", f"gui/{os.getuid()}", str(PLIST))
    if PLIST.exists():
        PLIST.unlink()
    return "Auto-start is off. Start the dashboard by hand with: ecom-agent ui --phone"


def tailscale_name() -> str | None:
    """The Mac's Tailscale address (MagicDNS name, else 100.x IP), if Tailscale is running."""
    exe = shutil.which("tailscale") or (TAILSCALE_APP if Path(TAILSCALE_APP).exists() else None)
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=5).stdout
        me = json.loads(out).get("Self") or {}
        name = (me.get("DNSName") or "").rstrip(".")
        ips = [i for i in me.get("TailscaleIPs") or [] if "." in i]
        return name or (ips[0] if ips else None)
    except Exception:
        return None


def bonjour_name() -> str | None:
    """The Mac's .local name (e.g. Eduardos-MacBook.local). It stays the same
    when the router gives the Mac a new address, so a Home Screen shortcut keeps working."""
    if sys.platform != "darwin":
        return None
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=5).stdout.strip()
        return f"{name}.local" if name else None
    except Exception:
        return None


def links(port: int = 8765) -> list[tuple[str, str]]:
    from .server import lan_ip, saved_token
    tok = saved_token()
    out = []
    local = bonjour_name()
    if local:
        out.append(("Home Wi-Fi (use this one: survives address changes)", f"http://{local}:{port}/?t={tok}"))
    out.append(("Home Wi-Fi (by address)", f"http://{lan_ip()}:{port}/?t={tok}"))
    ts = tailscale_name()
    out.append(("Anywhere (Tailscale)", f"http://{ts}:{port}/?t={tok}") if ts
               else ("Anywhere (Tailscale)", "not set up: install Tailscale on this Mac and your iPhone, sign in to both"))
    return out
