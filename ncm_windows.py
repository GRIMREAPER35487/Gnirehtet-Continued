"""
Gnirehtet Continued by Synthos - Windows host side of native USB (CDC-NCM) mode.

In native mode the headset exposes a USB network adapter ("UsbNcm Host Device" on Windows). Windows
Internet Connection Sharing (ICS) gives that adapter 192.168.137.1, serves DHCP to the headset and
routes (NATs) its traffic to the PC's internet connection. Everything here needs administrator rights.

Licensed under the Apache License, Version 2.0.
"""

import ctypes
import json
import os
import subprocess
from typing import List, Optional, Tuple

ICS_HOST_IP = "192.168.137.1"
ICS_SUBNET = "192.168.137.0/24"
FIREWALL_RULE = "Gnirehtet Quest USB"
# rules created by older versions (own DHCP server on 192.168.42.0/24)
OBSOLETE_FIREWALL_RULES = ["Gnirehtet DHCP", "Gnirehtet Subnet"]

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ICS_SCRIPT = os.path.join(SCRIPT_DIR, "setup_ics.ps1")

# setup_ics.ps1 exit codes
ICS_OK = 0
ICS_ERROR = 1
ICS_NOT_CONFIGURED = 2
ICS_CONFLICT = 3
ICS_NOT_ADMIN = 4

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def is_windows() -> bool:
    return os.name == "nt"


def is_admin() -> bool:
    if not is_windows():
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def run_powershell(command: str, timeout: float = 10.0) -> Tuple[int, str]:
    """Runs a PowerShell command; returns (exit code, stdout+stderr). -1 on timeout or launch failure."""
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            creationflags=_NO_WINDOW,
        )
        return res.returncode, ((res.stdout or "") + (res.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return -1, "TIMEOUT"
    except Exception as e:
        return -1, str(e)


def parse_adapters_json(text: str) -> List[dict]:
    """Parses ConvertTo-Json output (a single object or a list) into a list of dicts."""
    text = text.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    return []


def pick_ncm_adapter(adapters: List[dict]) -> Optional[dict]:
    """Prefers a Meta (VID_2833) adapter, then one that is Up."""
    if not adapters:
        return None

    def rank(a: dict):
        pnp = str(a.get("PnPDeviceID") or "").upper()
        return ("VID_2833" in pnp, a.get("Status") == "Up")

    return sorted(adapters, key=rank, reverse=True)[0]


def find_ncm_adapter() -> Optional[dict]:
    """Returns the headset's UsbNcm network adapter (Name, InterfaceDescription, ifIndex, Status, PnPDeviceID,
    InterfaceGuid), or None."""
    if not is_windows():
        return None
    code, out = run_powershell(
        "Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceDescription -match 'UsbNcm' } | "
        "Select-Object Name,InterfaceDescription,ifIndex,Status,PnPDeviceID,InterfaceGuid | ConvertTo-Json",
        timeout=8,
    )
    if code != 0:
        return None
    return pick_ncm_adapter(parse_adapters_json(out))


def adapter_ipv4_addresses(if_index: int) -> List[str]:
    """Non link-local IPv4 addresses of an adapter."""
    code, out = run_powershell(
        f"Get-NetIPAddress -InterfaceIndex {int(if_index)} -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
        "Select-Object -ExpandProperty IPAddress",
        timeout=6,
    )
    if code != 0:
        return []
    return [l.strip() for l in out.splitlines() if l.strip() and not l.strip().startswith("169.254.")]


# setup_ics.ps1 timeouts. Changing sharing can take Windows a long time, and a script killed halfway may leave
# sharing switched off, so these are generous. Restarting a hung ICS service takes up to ~45s more.
ICS_CHECK_TIMEOUT_SEC = 45.0
ICS_APPLY_TIMEOUT_SEC = 120.0
ICS_RESET_TIMEOUT_SEC = 180.0


def run_ics_script(if_index: int, check_only: bool = False, reset: bool = False, timeout: Optional[float] = None) -> Tuple[int, str]:
    """Runs setup_ics.ps1 non-interactively for the given headset adapter.
    With reset, the ICS service is restarted first (it can hang after a Windows restart)."""
    if timeout is None:
        timeout = ICS_CHECK_TIMEOUT_SEC if check_only else (ICS_RESET_TIMEOUT_SEC if reset else ICS_APPLY_TIMEOUT_SEC)
    args = [
        "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", ICS_SCRIPT, "-HeadsetIfIndex", str(int(if_index)), "-NonInteractive",
    ]
    if check_only:
        args.append("-CheckOnly")
    if reset:
        args.append("-Reset")
    try:
        res = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout, creationflags=_NO_WINDOW)
        return res.returncode, ((res.stdout or "") + (res.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return -1, "TIMEOUT"
    except Exception as e:
        return -1, str(e)


def ics_is_active(if_index: int) -> Optional[bool]:
    """True if ICS shares the internet connection to this adapter, False if not, None if unknown."""
    code, _ = run_ics_script(if_index, check_only=True)
    if code == ICS_OK:
        return True
    if code == ICS_NOT_CONFIGURED:
        return False
    return None


def ensure_ics(if_index: int) -> Tuple[int, str]:
    """Makes ICS share the PC's internet connection to the headset adapter. Idempotent.
    Returns (setup_ics.ps1 exit code, its last output line)."""
    if ics_is_active(if_index):
        return ICS_OK, "already active"
    code, out = run_ics_script(if_index)
    last = out.splitlines()[-1] if out else ""
    return code, last


def ensure_firewall() -> bool:
    """Allows inbound traffic from the headset subnet (streaming apps connect from the headset to the PC),
    and removes the rules of older versions."""
    for rule in OBSOLETE_FIREWALL_RULES:
        subprocess.run(
            ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={rule}"],
            capture_output=True, creationflags=_NO_WINDOW,
        )
    chk = subprocess.run(
        ["netsh", "advfirewall", "firewall", "show", "rule", f"name={FIREWALL_RULE}"],
        capture_output=True, text=True, errors="replace", creationflags=_NO_WINDOW,
    )
    if FIREWALL_RULE in (chk.stdout or ""):
        return True
    res = subprocess.run(
        ["netsh", "advfirewall", "firewall", "add", "rule", f"name={FIREWALL_RULE}",
         "dir=in", "action=allow", f"remoteip={ICS_SUBNET}", "profile=any"],
        capture_output=True, creationflags=_NO_WINDOW,
    )
    return res.returncode == 0


def ensure_private_profile(if_index: int):
    """Marks the headset's network Private if Windows has made it Public again (it does for networks it
    thinks are new, e.g. after ICS restarts)."""
    run_powershell(
        f"$p = Get-NetConnectionProfile -InterfaceIndex {int(if_index)} -ErrorAction SilentlyContinue; "
        "if ($p -and $p.NetworkCategory -ne 'Private') { "
        f"Set-NetConnectionProfile -InterfaceIndex {int(if_index)} -NetworkCategory Private -ErrorAction SilentlyContinue }}",
        timeout=15,
    )


def harden_adapter(if_index: int):
    """Keeps Windows from suspending the USB network adapter to save power, and marks its network Private."""
    run_powershell(
        f"$a = Get-NetAdapter -InterfaceIndex {int(if_index)} -ErrorAction SilentlyContinue; "
        "if ($a) { Disable-NetAdapterPowerManagement -Name $a.Name -NoRestart -ErrorAction SilentlyContinue }; "
        f"Set-NetConnectionProfile -InterfaceIndex {int(if_index)} -NetworkCategory Private -ErrorAction SilentlyContinue",
        timeout=15,
    )
