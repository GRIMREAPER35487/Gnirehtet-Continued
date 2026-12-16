"""
Gnirehtet Continued by Synthos - Auto-Recovery Watchdog & Supervisor
=====================================================================
A resilient supervisor for Gnirehtet reverse tethering (Android over USB).

Copyright (C) 2026 Synthos
Based on Gnirehtet by Genymobile, Copyright (C) 2017 Genymobile

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

import argparse
import errno
import glob
import hashlib
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import List, Optional, Tuple

import ncm_windows

# Default configurations
DEFAULT_PORT = 31416
DEFAULT_POLL_INTERVAL = 1.0
ADB_TIMEOUT_SEC = 4.0

# Process priority flag for Windows (High priority class)
HIGH_PRIORITY_CLASS = 0x00000080 if os.name == "nt" else 0

# Transport modes: "auto" tries native USB first and falls back to the ADB reverse relay
MODE_AUTO = "auto"
MODE_NATIVE = "native"
MODE_ADB = "adb"

# Native (CDC-NCM) setup retry backoff, in seconds
NATIVE_RETRY_BASE_DELAY = 30.0
NATIVE_RETRY_MAX_DELAY = 600.0
# Native: how long to wait for the UsbNcm adapter to appear on the PC after switching the USB mode
NATIVE_ADAPTER_TIMEOUT_SEC = 20.0
# Native: how long to wait for the headset to get an address on its USB interface. When ICS was already on,
# the address normally comes within seconds of asking; if not, ICS is reset (turned off and on) and the wait
# starts again: after a Windows restart, ICS can report sharing as enabled while its DHCP server does not answer.
NATIVE_LEASE_TIMEOUT_SEC = 60.0
NATIVE_LEASE_BEFORE_ICS_RESET_SEC = 20.0
# Native: ask the headset to restart DHCP if it has no address after this long (Android backs off between requests)
NATIVE_DHCP_KICK_AFTER_SEC = 8.0
# Native: how often the PC side (adapter up, ICS still sharing) is checked
NATIVE_PC_CHECK_INTERVAL_SEC = 30.0
# Native: address pinged from the headset through the USB interface to prove internet access
NATIVE_PING_TARGET = "1.1.1.1"
# Native: names of the USB network interface on the headset
NATIVE_IFACE_CANDIDATES = ("usb0", "ncm0")

# Legacy mode: address of the gnirehtet VPN interface on the device, and how long to wait for it after "am start"
VPN_CLIENT_ADDRESS = "10.0.0.2"
VPN_START_TIMEOUT_SEC = 15.0
# Legacy mode: a live tether always keeps one client connected to the relay; restart the tether after this long without one
RELAY_NO_CLIENT_TIMEOUT_SEC = 20.0
# Minimum delay between two "adb reconnect offline" attempts
ADB_RECONNECT_INTERVAL_SEC = 10.0
# Health checks: a restart of the tether kills every connection going through it (e.g. Virtual Desktop has
# to be restarted), so only restart once the link is really dead, never on a single slow or failed check.
HEALTH_CHECK_INTERVAL_SEC = 5.0
# number of consecutive failed health checks before the tether is restarted
HEALTH_FAILURES_BEFORE_RESTART = 3
# adb may be too slow to answer while the USB link is busy (streaming): if no check could even be
# performed for this long, count it as a failure
HEALTH_UNKNOWN_GIVE_UP_SEC = 60.0
# timeout of each adb command used by the health checks
HEALTH_ADB_TIMEOUT_SEC = 8.0
# the device may briefly disappear from "adb devices" (USB hiccup): wait this long before considering it gone
DEVICE_MISSING_GRACE_SEC = 10.0
# consecutive adb timeouts before restarting the adb server (only done while no tether is up)
ADB_TIMEOUTS_BEFORE_REPAIR = 3
RELAY_CLIENT_EVENT = re.compile(r"Client #(\d+) (connected|disconnected)")


class Colors:
    CYAN = "\033[96m" if sys.stdout.isatty() else ""
    GREEN = "\033[92m" if sys.stdout.isatty() else ""
    YELLOW = "\033[93m" if sys.stdout.isatty() else ""
    RED = "\033[91m" if sys.stdout.isatty() else ""
    BOLD = "\033[1m" if sys.stdout.isatty() else ""
    RESET = "\033[0m" if sys.stdout.isatty() else ""


def log_info(msg: str):
    timestamp = time.strftime("%H:%M:%S")
    print(f"[{timestamp}] {Colors.CYAN}[INFO]{Colors.RESET} {msg}")


def log_success(msg: str):
    timestamp = time.strftime("%H:%M:%S")
    print(f"[{timestamp}] {Colors.GREEN}{Colors.BOLD}[OK]{Colors.RESET} {msg}")


def log_warn(msg: str):
    timestamp = time.strftime("%H:%M:%S")
    print(f"[{timestamp}] {Colors.YELLOW}[WARN]{Colors.RESET} {msg}")


def log_error(msg: str):
    timestamp = time.strftime("%H:%M:%S")
    print(f"[{timestamp}] {Colors.RED}{Colors.BOLD}[ERROR]{Colors.RESET} {msg}")


def find_java(explicit_path: Optional[str] = None) -> str:
    """Dynamically locates a Java runtime without hardcoded user paths."""
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path

    env_java = os.getenv("JAVA")
    if env_java and os.path.isfile(env_java):
        return env_java

    java_home = os.getenv("JAVA_HOME")
    if java_home:
        candidate = os.path.join(java_home, "bin", "java.exe" if os.name == "nt" else "java")
        if os.path.isfile(candidate):
            return candidate

    which_java = shutil.which("java")
    if which_java:
        return which_java

    if os.name == "nt":
        # Search common Windows JDK installation directories dynamically
        search_patterns = [
            r"C:\Program Files\Eclipse Adoptium\jdk-*\bin\java.exe",
            r"C:\Program Files\Java\jdk-*\bin\java.exe",
            r"C:\Program Files\Microsoft\jdk-*\bin\java.exe",
            r"C:\Program Files\BellSoft\*\bin\java.exe",
        ]
        candidates = []
        for pat in search_patterns:
            candidates.extend(glob.glob(pat))
        if candidates:
            candidates.sort(reverse=True)
            return candidates[0]

    return "java"


def find_adb(explicit_path: Optional[str] = None) -> str:
    """Dynamically locates the ADB executable without hardcoded user paths."""
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path

    # Check the script directory first (never the working directory, which may be untrusted)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    local_name = "adb.exe" if os.name == "nt" else "adb"
    candidate = os.path.join(script_dir, local_name)
    if os.path.isfile(candidate):
        return candidate

    env_adb = os.getenv("ADB")
    if env_adb and os.path.isfile(env_adb):
        return env_adb

    # Check ANDROID_HOME or ANDROID_SDK_ROOT
    for sdk_env in ["ANDROID_HOME", "ANDROID_SDK_ROOT"]:
        sdk_root = os.getenv(sdk_env)
        if sdk_root:
            candidate = os.path.join(sdk_root, "platform-tools", local_name)
            if os.path.isfile(candidate):
                return candidate

    which_adb = shutil.which("adb")
    if which_adb:
        return which_adb

    if os.name == "nt":
        # Check standard user local app data SDK path dynamically
        local_app_data = os.getenv("LOCALAPPDATA", "")
        if local_app_data:
            candidate = os.path.join(local_app_data, r"Android\Sdk\platform-tools\adb.exe")
            if os.path.isfile(candidate):
                return candidate

    return "adb"


def find_jar(explicit_path: Optional[str] = None) -> str:
    """Dynamically locates gnirehtet.jar."""
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path

    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(script_dir, "gnirehtet.jar"),
        os.path.join(script_dir, "relay-java", "build", "libs", "gnirehtet.jar"),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate

    return "gnirehtet.jar"


def get_java_major_version(java_bin: str) -> Optional[int]:
    """Detects Java major version to determine feature compatibility."""
    try:
        res = subprocess.run([java_bin, "-version"], capture_output=True, text=True, timeout=3)
        output = res.stderr or res.stdout
        match = re.search(r'version "(?:1\.)?(\d+)', output)
        if match:
            return int(match.group(1))
    except Exception:
        pass
    return None


def get_default_jvm_args(java_bin: str) -> List[str]:
    """Selects optimal JVM flags based on Java version."""
    custom_args = os.getenv("GNIREHTET_JVM_ARGS")
    if custom_args:
        return custom_args.split()

    major = get_java_major_version(java_bin)
    # ZGC is standard production in Java 15+
    if major is not None and major >= 15:
        return ["-XX:+UseZGC", "-Xms512m", "-Xmx1g"]
    return ["-Xms512m", "-Xmx1g"]


def parse_ipv4_addr(ip_addr_output: str) -> Optional[str]:
    """First non link-local IPv4 address in "ip -o -4 addr show <iface>" output."""
    for m in re.finditer(r"inet\s+(\d+\.\d+\.\d+\.\d+)", ip_addr_output or ""):
        if not m.group(1).startswith("169.254."):
            return m.group(1)
    return None


def usb_functions_include_ncm(get_functions_output: str) -> bool:
    """"svc usb getFunctions" prints the current functions, e.g. "ncm" or "mtp,ncm" (adb is not listed)."""
    return any(f.strip() == "ncm" for f in re.split(r"[,\s]+", get_functions_output or ""))


def parse_ethernet_iface_filter(dumpsys_ethernet_output: str) -> Optional[str]:
    """Regex of the interfaces Android's Ethernet service manages ("Ethernet interface name filter: ...")."""
    m = re.search(r"Ethernet interface name filter:\s*(\S+)", dumpsys_ethernet_output or "")
    return m.group(1) if m else None


def ethernet_filter_matches(iface_filter: str, iface: str) -> bool:
    try:
        return re.fullmatch(iface_filter, iface) is not None
    except re.error:
        return False


def find_native_ifaces(ip_link_output: str) -> List[str]:
    """USB network interfaces (usb0/ncm0) present in "ip -o link" output, in preference order."""
    present = set(re.findall(r"^\d+:\s+([A-Za-z0-9_]+)[:@]", ip_link_output or "", re.MULTILINE))
    return [i for i in NATIVE_IFACE_CANDIDATES if i in present]


def same_subnet24(ip_a: str, ip_b: str) -> bool:
    return ip_a.rsplit(".", 1)[0] == ip_b.rsplit(".", 1)[0]


class GnirehtetSupervisor:
    def __init__(
        self,
        port: int = DEFAULT_PORT,
        serial: Optional[str] = None,
        adb_path: Optional[str] = None,
        java_path: Optional[str] = None,
        jar_path: Optional[str] = None,
        jvm_args: Optional[List[str]] = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        mode: str = MODE_AUTO,
        verbose: bool = False,
    ):
        self.port = port
        self.target_serial = serial or os.getenv("ANDROID_SERIAL")
        self.adb = find_adb(adb_path)
        self.java = find_java(java_path)
        self.jar = find_jar(jar_path)
        self.jvm_args = jvm_args if jvm_args is not None else get_default_jvm_args(self.java)
        self.poll_interval = poll_interval
        self.mode = mode
        self.verbose = verbose
        # why native USB cannot be used at all in this session (None if it can)
        self.native_disabled_reason = self.compute_native_disabled_reason()
        self.active_native_mode = False

        # Native USB link state
        self.native_iface: Optional[str] = None
        self.native_pc_ip: Optional[str] = None
        self.native_headset_ip: Optional[str] = None
        self.native_adapter_index: Optional[int] = None
        self.native_unsupported_serials = set()
        self.native_replugged_serials = set()  # devices whose USB link was re-plugged since the watchdog started
        self.firewall_ready = False
        self.ics_conflict_reported = False
        self.last_native_pc_check = 0.0

        self.relay_process: Optional[subprocess.Popen] = None
        self.current_serial: Optional[str] = None
        self.setup_failures = 0
        # Relay clients currently connected (tracked from the managed relay's log), and since when there is none
        self.relay_clients = set()
        self.relay_clients_lock = threading.Lock()
        self.relay_no_client_since: Optional[float] = time.time()
        self.last_adb_reconnect = 0.0
        self.is_connected = False
        self.adb_fail_count = 0
        self.running = True
        self.relay_down_reported = False
        self.external_relay_reported = False
        self.native_failures = 0
        self.native_retry_at = 0.0
        self.health_failures = 0
        self.health_unknown_since: Optional[float] = None
        self.last_health_check = 0.0
        # the headset app is restarted only when keeping its running VPN did not help
        self.force_app_restart = False
        self.relay_soft_repair_done = False
        self.device_missing_since: Optional[float] = None

    def run_adb(self, args: List[str], timeout: float = ADB_TIMEOUT_SEC, merge_output: bool = False) -> Tuple[int, str]:
        """Runs an adb command with timeout protection against USB hangs.
        With merge_output, returns stdout and stderr together (adb install reports failures on stderr)."""
        cmd = [self.adb] + args
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            self.adb_fail_count = 0
            if merge_output:
                return res.returncode, ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            return res.returncode, (res.stdout or res.stderr).strip()
        except subprocess.TimeoutExpired:
            self.adb_fail_count += 1
            log_warn(f"ADB command timed out ({timeout}s): {' '.join(cmd)}")
            if self.adb_fail_count >= ADB_TIMEOUTS_BEFORE_REPAIR:
                if self.is_connected:
                    # "adb kill-server" would drop the reverse tunnel, and every connection with it
                    log_warn("ADB is slow to answer; not restarting it while the tether is up.")
                    self.adb_fail_count = 0
                else:
                    self.repair_adb()
            return -1, "TIMEOUT"
        except Exception as e:
            return -1, str(e)

    def repair_adb(self):
        """Restarts the ADB host server if USB transport locks up."""
        log_warn("ADB daemon appears unresponsive. Restarting ADB host server...")
        try:
            subprocess.run([self.adb, "kill-server"], timeout=3)
            time.sleep(0.5)
            subprocess.run([self.adb, "start-server"], timeout=5)
            self.adb_fail_count = 0
            log_info("ADB host server restarted successfully.")
        except Exception as e:
            log_error(f"Failed to restart ADB server: {e}")

    def is_relay_listening(self) -> bool:
        """Checks if the relay port is in use, without connecting to it (a connection would be seen
        by the relay as a client connecting and disconnecting)."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", self.port))
            except OSError as e:
                return e.errno in (errno.EADDRINUSE, errno.EACCES) or getattr(e, "winerror", None) in (10048, 10013)
            return False

    def is_relay_alive(self) -> bool:
        """True if the managed relay process runs, or if an external relay already listens on the port."""
        if self.relay_process and self.relay_process.poll() is None:
            return True
        return self.is_relay_listening()

    def start_relay_server(self):
        """Starts the Java relay server with high priority and configured JVM flags."""
        if self.is_relay_listening():
            if not self.external_relay_reported:
                log_info(f"Relay server is already listening on port {self.port}.")
                self.external_relay_reported = True
            return
        self.external_relay_reported = False

        jvm_flags_str = " ".join(self.jvm_args) if self.jvm_args else "default"
        log_info(f"Starting Java relay server on port {self.port} [{jvm_flags_str}]...")

        cmd = [self.java] + self.jvm_args + ["-jar", self.jar, "relay", "-p", str(self.port)]
        
        with self.relay_clients_lock:
            self.relay_clients.clear()
            self.relay_no_client_since = time.time()
        self.relay_process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",  # never fail on undecodable relay output
            bufsize=1,
            creationflags=HIGH_PRIORITY_CLASS
        )

        def _drain_relay_stdout(proc):
            # Keep draining until EOF: if the pipe filled up, the relay would block on its next log line
            while True:
                try:
                    line = proc.stdout.readline()
                except (OSError, ValueError):
                    break  # pipe closed
                if not line:
                    break  # EOF
                try:
                    clean_line = line.strip()
                    if not clean_line:
                        continue
                    self.track_relay_client(clean_line)
                    # Print connection lifecycle and packet stream in real time
                    if self.verbose:
                        print(f"[{time.strftime('%H:%M:%S')}] {Colors.CYAN}[RELAY]{Colors.RESET} {clean_line}")
                    elif any(k in clean_line for k in ["Open", "Close", "connected", "disconnected", "dropped", "ERROR", "Exception", "WARN"]):
                        print(f"[{time.strftime('%H:%M:%S')}] {Colors.CYAN}[RELAY]{Colors.RESET} {clean_line}")
                except Exception:
                    pass  # a single bad line must not stop the drainer

        threading.Thread(target=_drain_relay_stdout, args=(self.relay_process,), daemon=True, name="RelayDrainer").start()

        time.sleep(0.8)
        if self.is_relay_listening():
            log_success("Relay server successfully started and listening.")
        else:
            log_warn("Relay server launched, waiting for port to bind...")

    def stop_relay_server(self):
        """Stops the managed Java relay server."""
        if self.relay_process and self.relay_process.poll() is None:
            log_info("Stopping relay server process...")
            self.relay_process.terminate()
            try:
                self.relay_process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.relay_process.kill()
        self.relay_process = None

    def get_connected_devices(self) -> Optional[List[Tuple[str, str]]]:
        """Returns list of (serial, state) for connected devices, or None if adb did not answer."""
        code, out = self.run_adb(["devices"])
        if code == -1:
            return None
        if code != 0 or not out:
            return []
        devices = []
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2:
                devices.append((parts[0], parts[1]))
        return devices

    # ------------------------------------------------------------------ native USB (CDC-NCM)

    def compute_native_disabled_reason(self) -> Optional[str]:
        if self.mode == MODE_ADB:
            return "ADB mode requested"
        if not ncm_windows.is_windows():
            return "native USB mode is only supported on Windows"
        if not ncm_windows.is_admin():
            return "native USB mode needs administrator rights (start run_watchdog.cmd, which asks for them)"
        return None

    def native_possible(self, serial: str) -> bool:
        return self.native_disabled_reason is None and serial not in self.native_unsupported_serials

    def relay_needed(self) -> bool:
        """The relay is only needed by the ADB reverse transport."""
        if self.native_disabled_reason is not None:
            return True
        return self.is_connected and not self.active_native_mode

    def schedule_native_retry(self, reason: str):
        self.native_failures += 1
        delay = min(NATIVE_RETRY_BASE_DELAY * (2 ** (self.native_failures - 1)), NATIVE_RETRY_MAX_DELAY)
        if self.mode == MODE_NATIVE:
            delay = min(delay, 60.0)
        self.native_retry_at = time.monotonic() + delay
        fallback = "" if self.mode == MODE_NATIVE else " Using the ADB reverse relay meanwhile."
        log_warn(f"Native USB not available: {reason}. Next attempt in {int(delay)}s.{fallback}")

    def device_shell(self, serial: str, command: str, timeout: float = ADB_TIMEOUT_SEC) -> Tuple[int, str]:
        return self.run_adb(["-s", serial, "shell", command], timeout=timeout)

    def headset_ipv4(self, serial: str, iface: str, timeout: float = ADB_TIMEOUT_SEC) -> Tuple[int, Optional[str]]:
        code, out = self.device_shell(serial, f"ip -o -4 addr show {iface}", timeout=timeout)
        return code, (parse_ipv4_addr(out) if code == 0 else None)

    def kick_headset_dhcp(self, serial: str, iface: str):
        """Makes the headset ask for an address right away, instead of waiting for its DHCP retry backoff."""
        self.device_shell(serial, f"cmd ethernet set-ip-configuration {iface} dhcp", timeout=8.0)

    def switch_usb_to_ncm(self, serial: str, replug: bool = False) -> Optional[str]:
        """Puts the headset's USB port in network (NCM) mode. Returns None on success, else the reason.
        With replug, the USB link is reset even if already in network mode, as if the cable was replugged:
        Windows does not always answer on an adapter it did not see (re)appear, e.g. after a PC restart."""
        code, out = self.device_shell(serial, "svc usb getFunctions")
        if code == 0 and usb_functions_include_ncm(out):
            if not replug:
                return None
            log_info(f"Reconnecting the USB network link of [{serial}] (like replugging the cable)...")
            code, out = self.device_shell(serial, "svc usb resetUsbGadget", timeout=10.0)
            if code != 0 or "usage" in out.lower() or "unknown" in out.lower():
                # older Android without resetUsbGadget: leave network mode, then enter it again
                self.device_shell(serial, "svc usb setFunctions", timeout=10.0)
            time.sleep(1.5)
            code, _ = self.run_adb(["-s", serial, "wait-for-device"], timeout=25.0)
            if code != 0:
                return "the headset did not come back on adb after reconnecting its USB link"
        log_info(f"Switching the USB mode of [{serial}] to network (NCM)...")
        code, out = self.device_shell(serial, "svc usb setFunctions ncm", timeout=10.0)
        if code != 0 and "setCurrentFunctions" not in out:
            return f"could not switch the USB mode ({out or 'no output'})"
        # the USB device re-enumerates: adb disappears for a few seconds
        time.sleep(1.5)
        code, _ = self.run_adb(["-s", serial, "wait-for-device"], timeout=25.0)
        if code != 0:
            return "the headset did not come back on adb after switching the USB mode"
        if self.is_connected and not self.active_native_mode:
            # ADB reverse mode is running meanwhile: the re-enumeration dropped its tunnel
            self.run_adb(["-s", serial, "reverse", "localabstract:gnirehtet", f"tcp:{self.port}"])
        code, out = self.device_shell(serial, "svc usb getFunctions")
        if code == 0 and usb_functions_include_ncm(out):
            return None
        return "the headset did not keep the network (NCM) USB mode"

    def find_headset_iface(self, serial: str) -> Tuple[Optional[str], Optional[str]]:
        """Returns (interface, None) if the headset has a USB network interface that Android manages as
        Ethernet, else (None, reason). Marks the device unsupported when Android would never use it."""
        code, out = self.device_shell(serial, "dumpsys ethernet", timeout=8.0)
        if code != 0:
            return None, "could not query the headset's Ethernet service"
        iface_filter = parse_ethernet_iface_filter(out)
        if iface_filter is None:
            self.native_unsupported_serials.add(serial)
            return None, "this device has no Ethernet service, so it cannot use a USB network link"
        code, links = self.device_shell(serial, "ip -o link")
        present = find_native_ifaces(links if code == 0 else "")
        if not present:
            return None, "the headset has no USB network interface (usb0/ncm0) yet"
        for iface in present:
            if ethernet_filter_matches(iface_filter, iface):
                return iface, None
        self.native_unsupported_serials.add(serial)
        return None, f"Android on this device does not manage {'/'.join(present)} as Ethernet (filter {iface_filter})"

    def wait_for_ncm_adapter(self) -> Optional[dict]:
        deadline = time.time() + NATIVE_ADAPTER_TIMEOUT_SEC
        while True:
            adapter = ncm_windows.find_ncm_adapter()
            if adapter and adapter.get("Status") == "Up":
                return adapter
            if time.time() >= deadline:
                return None
            time.sleep(1.0)

    def prepare_pc_side(self, adapter: dict) -> Tuple[bool, bool]:
        """Makes Windows share its internet connection to the headset adapter.
        Returns (ok, changed): changed is True if ICS had to be (re)configured."""
        if_index = int(adapter["ifIndex"])
        # every time: Windows marks the network Public again whenever it thinks it is a new one
        ncm_windows.harden_adapter(if_index)
        if not self.firewall_ready:
            self.firewall_ready = ncm_windows.ensure_firewall()
            if not self.firewall_ready:
                log_warn("Could not add the Windows Firewall rule for the headset subnet; apps connecting to the PC may be blocked.")

        active = ncm_windows.ics_is_active(if_index)
        if active:
            return True, False
        log_info(f"Sharing the PC's internet connection with '{adapter.get('Name')}' (Windows ICS)...")
        code, out = ncm_windows.run_ics_script(if_index)
        if code == ncm_windows.ICS_OK:
            log_success("Windows Internet Connection Sharing is active for the headset.")
            self.ics_conflict_reported = False
            return True, True
        if code == ncm_windows.ICS_CONFLICT:
            if not self.ics_conflict_reported:
                log_warn("Windows Internet Connection Sharing is already used by another connection. "
                         "Run setup_ics.cmd once to move it to the headset.")
                self.ics_conflict_reported = True
            return False, False
        last = out.splitlines()[-1] if out else "no output"
        if code == -1 and ncm_windows.ics_is_active(if_index):
            # the script timed out, but after the change was made
            log_success("Windows Internet Connection Sharing is active for the headset.")
            return True, True
        log_warn(f"Windows Internet Connection Sharing setup failed (code {code}): {last}")
        return False, False

    def reset_ics(self, adapter: dict) -> Optional[str]:
        """Turns ICS off and on again for the headset adapter. Returns the PC's address on it, or None."""
        if_index = int(adapter["ifIndex"])
        log_warn("Windows reports Internet Connection Sharing as on, but the headset gets no address from it "
                 "(the ICS service can hang after a Windows restart). Restarting the ICS service...")
        code, out = ncm_windows.run_ics_script(if_index, reset=True)
        if code != ncm_windows.ICS_OK:
            last = out.splitlines()[-1] if out else "no output"
            log_warn(f"Restarting Windows Internet Connection Sharing reported a problem (code {code}): {last}")
            # never trust the exit code alone (a timeout may come after the change was made): check the real state
            if code == ncm_windows.ICS_CONFLICT or not ncm_windows.ics_is_active(if_index):
                return None
        log_success("Windows Internet Connection Sharing restarted and active for the headset.")
        return self.wait_for_pc_ip(if_index)

    def wait_for_pc_ip(self, if_index: int) -> Optional[str]:
        """ICS gives the headset adapter its address (192.168.137.1) a moment after being enabled."""
        deadline = time.time() + 10.0
        while True:
            ips = ncm_windows.adapter_ipv4_addresses(if_index)
            if ips:
                return ncm_windows.ICS_HOST_IP if ncm_windows.ICS_HOST_IP in ips else ips[0]
            if time.time() >= deadline:
                return None
            time.sleep(1.0)

    def wait_for_headset_lease(self, serial: str, iface: str, pc_ip: str, kick_now: bool,
                               timeout: Optional[float] = None) -> Optional[str]:
        """Waits for the headset to get an address in the PC's subnet. Returns it, or None."""
        if timeout is None:
            timeout = NATIVE_LEASE_TIMEOUT_SEC
        start = time.time()
        last_kick = 0.0
        if kick_now:
            self.kick_headset_dhcp(serial, iface)
            last_kick = time.time()
        while True:
            code, ip = self.headset_ipv4(serial, iface)
            if ip and same_subnet24(ip, pc_ip):
                return ip
            now = time.time()
            if now - start >= timeout:
                return None
            if now - start >= NATIVE_DHCP_KICK_AFTER_SEC and now - last_kick >= 15.0:
                log_info(f"No address on the headset's {iface} yet; asking it to request one again...")
                self.kick_headset_dhcp(serial, iface)
                last_kick = now
            time.sleep(1.0)

    def headset_reaches_internet(self, serial: str, iface: str, attempts: int = 1, timeout: float = ADB_TIMEOUT_SEC + 4) -> Optional[bool]:
        """Pings an internet address from the headset through its USB interface. None if adb timed out."""
        result: Optional[bool] = False
        for i in range(attempts):
            code, out = self.device_shell(serial, f"ping -c 1 -W 3 -I {iface} {NATIVE_PING_TARGET}", timeout=timeout)
            if code == -1:
                result = None
            elif code == 0 and " 0% packet loss" in out:
                return True
            if i + 1 < attempts:
                time.sleep(2.0)
        return result

    def connect_pc_side(self, iface: str) -> Optional[Tuple[dict, str, bool]]:
        """Finds the headset's adapter on the PC and shares the internet connection to it.
        Returns (adapter, PC address, ICS changed), or None after scheduling a retry."""
        adapter = self.wait_for_ncm_adapter()
        if not adapter:
            self.schedule_native_retry("Windows did not show an active 'UsbNcm Host Device' network adapter")
            return None
        if_index = int(adapter["ifIndex"])
        log_info(f"PC adapter: '{adapter.get('Name')}' (ifIndex {if_index}). Headset interface: {iface}.")
        ok, ics_changed = self.prepare_pc_side(adapter)
        if not ok:
            self.schedule_native_retry("Windows Internet Connection Sharing could not be enabled for the headset")
            return None
        pc_ip = self.wait_for_pc_ip(if_index)
        if not pc_ip:
            self.schedule_native_retry(f"the PC adapter '{adapter.get('Name')}' got no address from ICS")
            return None
        return adapter, pc_ip, ics_changed

    def stop_adb_transport(self, serial: str):
        """Native mode carries the traffic itself: the VPN would capture it, and the relay is unused."""
        self.run_adb(["-s", serial, "shell", "am", "force-stop", "com.genymobile.gnirehtet"])
        self.run_adb(["-s", serial, "reverse", "--remove-all"])
        self.stop_relay_server()

    def bring_up_native(self, serial: str) -> bool:
        """Brings up the native USB network link end to end. On failure, logs the reason, schedules a retry
        and returns False (the caller decides whether to fall back to the ADB reverse relay)."""
        log_info(f"Bringing up the native USB network link on [{serial}]...")

        # The first time in this run, reconnect the USB link even if the headset is already in network mode:
        # after a PC restart Windows may not answer on the adapter until it sees it (re)appear.
        replug = serial not in self.native_replugged_serials
        self.native_replugged_serials.add(serial)
        reason = self.switch_usb_to_ncm(serial, replug=replug)
        if reason:
            self.schedule_native_retry(reason)
            return False

        iface, reason = self.find_headset_iface(serial)
        if not iface:
            if serial in self.native_unsupported_serials:
                log_warn(f"Native USB is not supported on [{serial}]: {reason}. Using the ADB reverse relay for this device.")
                return False
            self.schedule_native_retry(reason)
            return False

        link = self.connect_pc_side(iface)
        if not link:
            return False
        adapter, pc_ip, ics_changed = link
        if_index = int(adapter["ifIndex"])

        log_info(f"Waiting for the headset to get an address from the PC ({pc_ip})...")
        if ics_changed:
            headset_ip = self.wait_for_headset_lease(serial, iface, pc_ip, kick_now=True)
        else:
            # ICS was already on: the headset gets an address within seconds of asking when everything works
            headset_ip = self.wait_for_headset_lease(serial, iface, pc_ip, kick_now=True,
                                                     timeout=NATIVE_LEASE_BEFORE_ICS_RESET_SEC)
            if not headset_ip:
                # 1. reconnect the USB link, so Windows sees the adapter (re)appear
                log_warn("The headset gets no address from the PC. Reconnecting its USB network link...")
                if self.switch_usb_to_ncm(serial, replug=True) is None:
                    link = self.connect_pc_side(iface)
                    if not link:
                        return False
                    adapter, pc_ip, _ = link
                    if_index = int(adapter["ifIndex"])
                    headset_ip = self.wait_for_headset_lease(serial, iface, pc_ip, kick_now=True,
                                                             timeout=NATIVE_LEASE_BEFORE_ICS_RESET_SEC)
            if not headset_ip:
                # 2. the ICS service itself can hang: restart it
                pc_ip = self.reset_ics(adapter)
                if pc_ip:
                    headset_ip = self.wait_for_headset_lease(serial, iface, pc_ip, kick_now=True)
        if not headset_ip:
            self.schedule_native_retry(f"the headset got no address on {iface} from Windows Internet Connection Sharing")
            return False

        # From here on the USB network carries the traffic: stop the VPN, which would capture it
        self.stop_adb_transport(serial)
        if not self.headset_reaches_internet(serial, iface, attempts=3):
            self.schedule_native_retry(f"the headset has an address ({headset_ip}) but cannot reach the internet through the PC")
            return False

        self.native_iface = iface
        self.native_pc_ip = pc_ip
        self.native_headset_ip = headset_ip
        self.native_adapter_index = if_index
        self.native_failures = 0
        self.native_retry_at = 0.0
        self.last_native_pc_check = time.time()
        self.active_native_mode = True
        log_success(f"Native USB link active on [{serial}]: headset {headset_ip} on {iface}, PC {pc_ip} ('{adapter.get('Name')}'). "
                    "No VPN or relay in the path.")
        return True

    def check_native_pc_side(self) -> Optional[bool]:
        """Periodic PC-side check: the adapter is still up, and ICS still shares to it (re-applied if not).
        Returns False if the adapter is gone, None if unknown."""
        adapter = ncm_windows.find_ncm_adapter()
        if not adapter or adapter.get("Status") != "Up":
            log_warn("The headset's USB network adapter is gone or down on the PC.")
            return False
        if_index = int(adapter["ifIndex"])
        if if_index != self.native_adapter_index:
            log_warn("Windows shows a different USB network adapter for the headset; reconfiguring.")
            return False
        active = ncm_windows.ics_is_active(if_index)
        if active is False:
            log_warn("Windows Internet Connection Sharing stopped sharing to the headset; re-enabling it...")
            ok, _ = self.prepare_pc_side(adapter)
            return True if ok else None
        ncm_windows.ensure_private_profile(if_index)
        return True

    def check_native_health(self, serial: str) -> Optional[bool]:
        t = HEALTH_ADB_TIMEOUT_SEC
        iface = self.native_iface or "usb0"
        if time.time() - self.last_native_pc_check >= NATIVE_PC_CHECK_INTERVAL_SEC:
            self.last_native_pc_check = time.time()
            pc_ok = self.check_native_pc_side()
            if pc_ok is False:
                return False
        code, ip = self.headset_ipv4(serial, iface, timeout=t)
        if code == -1:
            return None
        if not ip:
            log_warn(f"The headset lost its address on {iface}; asking it to request one again...")
            self.kick_headset_dhcp(serial, iface)
            return False
        if ip != self.native_headset_ip:
            log_info(f"The headset's address on {iface} changed: {self.native_headset_ip} -> {ip}")
            self.native_headset_ip = ip
        return self.headset_reaches_internet(serial, iface, attempts=1, timeout=t)

    def try_switch_back_to_native(self, serial: str):
        """In ADB reverse fallback, retries native USB (under backoff) and switches over if it comes up."""
        if self.active_native_mode or not self.native_possible(serial):
            return
        if time.monotonic() < self.native_retry_at:
            return
        log_info("Retrying the native USB link (the ADB reverse relay stays up meanwhile)...")
        if self.bring_up_native(serial):
            self.health_failures = 0
            self.health_unknown_since = None
            log_success("Switched from the ADB reverse relay to the native USB link.")
        elif not self.is_vpn_up(serial):
            # the attempt stopped the VPN (internet check failed after the lease): restore the relay
            log_warn("Restoring the ADB reverse relay...")
            self.force_app_restart = True
            self.handle_disconnect()

    def check_tunnel_health(self, serial: str) -> Optional[bool]:
        """Verifies if the tether connection is active and healthy.
        Returns True if healthy, False if broken, None if it could not be determined (adb timed out)."""
        t = HEALTH_ADB_TIMEOUT_SEC
        if self.active_native_mode:
            return self.check_native_health(serial)

        code, out = self.run_adb(["-s", serial, "shell", "pidof", "com.genymobile.gnirehtet"], timeout=t)
        if code == -1:
            return None
        if code != 0 or not out.strip():
            return False
        code, out = self.run_adb(["-s", serial, "shell", "ip", "-o", "-4", "addr"], timeout=t)
        if code == -1:
            return None
        if code != 0 or f"{VPN_CLIENT_ADDRESS}/" not in out:
            return False
        code, out = self.run_adb(["-s", serial, "reverse", "--list"], timeout=t)
        if code == -1:
            return None
        if code != 0 or "localabstract:gnirehtet" not in out:
            # the app and its VPN are fine, only the reverse rule is gone (e.g. adb reconnected):
            # restore it in place instead of restarting the app, so existing connections survive
            log_warn("adb reverse tunnel missing; restoring it...")
            code, out = self.run_adb(["-s", serial, "reverse", "localabstract:gnirehtet", f"tcp:{self.port}"], timeout=t)
            return code == 0
        return True

    def track_relay_client(self, line: str):
        """Keeps track of the relay clients from the relay log ("Client #N connected/disconnected")."""
        m = RELAY_CLIENT_EVENT.search(line)
        if not m:
            return
        with self.relay_clients_lock:
            if m.group(2) == "connected":
                self.relay_clients.add(m.group(1))
                self.relay_no_client_since = None
                self.relay_soft_repair_done = False
            else:
                self.relay_clients.discard(m.group(1))
                if not self.relay_clients and self.relay_no_client_since is None:
                    self.relay_no_client_since = time.time()

    def relay_has_lost_client(self) -> bool:
        """True if the managed relay has had no client for too long (the device side of the tunnel is dead).
        Not applicable to an external relay, whose log is not visible."""
        if not self.relay_process or self.relay_process.poll() is not None:
            return False
        with self.relay_clients_lock:
            since = self.relay_no_client_since
        return since is not None and time.time() - since > RELAY_NO_CLIENT_TIMEOUT_SEC

    def reconnect_offline_devices(self, devices: List[Tuple[str, str]]):
        """A USB hiccup often leaves the device "offline" in adb until it is replugged: ask adb to reconnect it."""
        offline = [s for s, state in devices if state == "offline"]
        if not offline or time.time() - self.last_adb_reconnect < ADB_RECONNECT_INTERVAL_SEC:
            return
        self.last_adb_reconnect = time.time()
        log_warn(f"Device offline in adb: [{', '.join(offline)}]. Reconnecting...")
        self.run_adb(["reconnect", "offline"], timeout=10.0)

    def is_vpn_up(self, serial: str) -> bool:
        """True if the gnirehtet VPN interface (address 10.0.0.2) is up on the device."""
        code, out = self.run_adb(["-s", serial, "shell", "ip", "-o", "-4", "addr"])
        return code == 0 and f"{VPN_CLIENT_ADDRESS}/" in out

    @staticmethod
    def find_apk() -> Optional[str]:
        """Locates the gnirehtet APK bundled next to this script (or a local release build)."""
        script_dir = os.path.dirname(os.path.abspath(__file__))
        for candidate in [
            os.path.join(script_dir, "gnirehtet.apk"),
            os.path.join(script_dir, "app", "build", "outputs", "apk", "release", "gnirehtet-release.apk"),
        ]:
            if os.path.isfile(candidate):
                return candidate
        return None

    def ensure_apk_up_to_date(self, serial: str):
        """Installs the bundled APK if the app is missing on the device, or if the installed APK is a
        different build (compared by SHA-256: Android keeps the installed APK file unchanged)."""
        apk_path = self.find_apk()
        if not apk_path:
            return
        with open(apk_path, "rb") as f:
            local_hash = hashlib.sha256(f.read()).hexdigest()

        code, out = self.run_adb(["-s", serial, "shell", "pm", "path", "com.genymobile.gnirehtet"])
        installed_path = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:") and line.endswith("base.apk"):
                installed_path = line[len("package:"):]
                break
            if line.startswith("package:") and installed_path is None:
                installed_path = line[len("package:"):]

        if installed_path is None:
            reason = "missing"
        else:
            code, out = self.run_adb(["-s", serial, "shell", "sha256sum", installed_path])
            remote_hash = out.split()[0].lower() if code == 0 and out.split() else None
            if remote_hash is None:
                return  # cannot compare (no sha256sum on the device): keep the installed app
            if remote_hash == local_hash:
                return
            reason = "outdated"

        log_info(f"Gnirehtet APK {reason} on [{serial}]. Installing {os.path.basename(apk_path)}...")
        code, out = self.run_adb(["-s", serial, "install", "-r", apk_path], timeout=30.0, merge_output=True)
        if code == 0 and "Success" in out:
            log_success(f"Gnirehtet APK installed on [{serial}].")
        elif "VERSION_DOWNGRADE" in out:
            log_warn(f"The installed app on [{serial}] is newer than {os.path.basename(apk_path)}; keeping it.")
        elif "UPDATE_INCOMPATIBLE" in out:
            # Android refuses updates signed with another key: replace the app (the VPN permission
            # prompt will be shown again on the headset)
            log_warn(f"The installed app on [{serial}] is signed with a different key. Reinstalling it...")
            self.run_adb(["-s", serial, "uninstall", "com.genymobile.gnirehtet"], timeout=15.0)
            code, out = self.run_adb(["-s", serial, "install", apk_path], timeout=30.0, merge_output=True)
            if code == 0 and "Success" in out:
                log_success(f"Gnirehtet APK reinstalled on [{serial}]. Accept the VPN prompt on the headset.")
            else:
                log_warn(f"APK install failed on [{serial}]: {out}")
        else:
            log_warn(f"APK install failed on [{serial}]: {out}")

    def setup_headset_tether(self, serial: str) -> bool:
        """Brings up the native USB network link if possible, else the ADB reverse relay (VPN on the headset)."""
        self.active_native_mode = False
        native_due = self.native_possible(serial) and time.monotonic() >= self.native_retry_at
        if self.mode == MODE_NATIVE and not native_due:
            return False  # native-only: wait for the next native attempt, no fallback
        log_info(f"Device connected: [{serial}]. Configuring tether...")

        # 1. Native USB first (unless disabled, unsupported on this device, or waiting for a retry)
        if native_due and self.bring_up_native(serial):
            return True
        if self.mode == MODE_NATIVE:
            if serial in self.native_unsupported_serials:
                log_error(f"Native USB is not supported on [{serial}] and the ADB fallback is disabled (--mode native).")
            return False

        # 2. ADB reverse relay.
        # Keep a running VPN: restarting the app would kill every connection going through it
        # (e.g. Virtual Desktop), while the app reconnects to the relay by itself and the relay resumes its connections.
        # On quick retries, keep the app alive so a pending VPN permission prompt is not killed every cycle.
        keep_vpn = not self.force_app_restart and self.is_vpn_up(serial)
        self.force_app_restart = False
        if keep_vpn:
            log_info(f"The VPN is still up on [{serial}]: keeping it, so open connections survive.")
        elif self.setup_failures % 3 == 0:
            self.run_adb(["-s", serial, "shell", "am", "force-stop", "com.genymobile.gnirehtet"])

        # install the bundled APK if it is missing or differs from the installed one
        self.ensure_apk_up_to_date(serial)

        # Ensure the relay server is running
        self.start_relay_server()

        # Establish reverse tunnel
        self.run_adb(["-s", serial, "reverse", "--remove-all"])
        code, out = self.run_adb(["-s", serial, "reverse", "localabstract:gnirehtet", f"tcp:{self.port}"])
        if code != 0:
            log_error(f"Failed to set adb reverse: {out}")
            return False

        if keep_vpn and self.is_vpn_up(serial):
            log_success(f"Tether active on [{serial}] via the ADB reverse relay (VPN kept).")
            return True

        # Start VPN intent on Android
        intent_cmd = [
            "-s", serial,
            "shell", "am", "start",
            "-a", "com.genymobile.gnirehtet.START",
            "-n", "com.genymobile.gnirehtet/.GnirehtetActivity",
            "--esa", "dnsServers", "1.1.1.1,8.8.8.8",
        ]
        # A headset that sits idle (screen off) may defer the activity launch, so the VPN never starts
        self.run_adb(["-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP"])
        code, out = self.run_adb(intent_cmd)
        if code != 0:
            log_error(f"Failed to start Android VPN service: {out}")
            return False

        # "am start" succeeding does not mean the VPN is up: wait until the tunnel interface exists
        deadline = time.time() + VPN_START_TIMEOUT_SEC
        while not self.is_vpn_up(serial):
            if time.time() >= deadline:
                log_warn(f"VPN did not come up on [{serial}]. Wake the headset (or accept the VPN prompt); retrying...")
                return False
            time.sleep(0.5)

        log_success(f"Tether active on [{serial}] via the ADB reverse relay.")
        return True

    def teardown_headset_tether(self, serial: str):
        """Stops the VPN service on the device and clears tunnels."""
        log_info(f"Tearing down tether on [{serial}]...")
        self.run_adb(["-s", serial, "shell", "am", "force-stop", "com.genymobile.gnirehtet"])
        self.run_adb(["-s", serial, "reverse", "--remove-all"])

    def health_check_says_dead(self, healthy: Optional[bool]) -> bool:
        """Records a health check result; True once the tether must be restarted."""
        now = time.time()
        if healthy is True:
            if self.health_failures:
                log_success("Tether link recovered.")
            self.health_failures = 0
            self.health_unknown_since = None
            return False
        if healthy is None:
            # adb did not answer in time: not a proof that the link is dead
            if self.health_unknown_since is None:
                self.health_unknown_since = now
                log_warn("Health check inconclusive (adb is slow to answer); not restarting the tether.")
            if now - self.health_unknown_since < HEALTH_UNKNOWN_GIVE_UP_SEC:
                return False
            self.health_unknown_since = now  # count one failure per give-up period
        self.health_failures += 1
        if self.health_failures < HEALTH_FAILURES_BEFORE_RESTART:
            log_warn(f"Health check failed ({self.health_failures}/{HEALTH_FAILURES_BEFORE_RESTART}); checking again before restarting...")
            return False
        return True

    def handle_disconnect(self):
        """Handles link drop and state reset."""
        self.health_failures = 0
        self.health_unknown_since = None
        self.last_health_check = time.time()
        self.setup_failures = 0
        if self.is_connected:
            log_warn("Device disconnected or cable wiggled! Auto-recovery active...")
            self.is_connected = False
            self.current_serial = None
        self.active_native_mode = False

    def supervisor_loop(self):
        """Main resilient supervision loop."""
        if os.name == "nt":
            os.system("title Gnirehtet Continued by Synthos")
        print(f"{Colors.BOLD}{Colors.CYAN}====================================================={Colors.RESET}")
        print(f"{Colors.BOLD}           Gnirehtet Continued by Synthos            {Colors.RESET}")
        print(f"{Colors.BOLD}{Colors.CYAN}====================================================={Colors.RESET}")
        log_info(f"ADB:   {self.adb}")
        log_info(f"Java:  {self.java}")
        log_info(f"JAR:   {self.jar}")
        log_info(f"Port:  {self.port}")
        mode_str = {
            MODE_AUTO: "Auto (native USB network link, ADB reverse relay as fallback)",
            MODE_NATIVE: "Native USB network link only",
            MODE_ADB: "ADB reverse relay only",
        }[self.mode]
        log_info(f"Mode:  {mode_str}")
        if self.native_disabled_reason and self.mode != MODE_ADB:
            log_warn(f"Native USB disabled: {self.native_disabled_reason}. Using the ADB reverse relay.")
        if self.target_serial:
            log_info(f"Target Serial: {self.target_serial}")

        # The relay is started up front only when native USB cannot be used; otherwise on fallback
        if self.relay_needed():
            self.start_relay_server()

        log_info("Waiting for Android / Quest device to connect...")

        while self.running:
            try:
                # 1. Ensure relay server process is alive (only the ADB reverse transport uses it)
                if self.relay_needed():
                    if self.is_relay_alive():
                        self.relay_down_reported = False
                    else:
                        # log only on state change, not on every poll
                        if not self.relay_down_reported:
                            log_warn("Relay server process is not running. Restarting...")
                            self.relay_down_reported = True
                        self.start_relay_server()

                # 2. Check connected devices
                devices = self.get_connected_devices()
                if devices is None:
                    # adb did not answer (busy USB link): do not conclude anything
                    time.sleep(self.poll_interval)
                    continue
                ready_devices = [s for s, state in devices if state == "device"]
                unauth_devices = [s for s, state in devices if state == "unauthorized"]

                if unauth_devices:
                    log_warn("Device unauthorized! Check headset/phone to allow USB debugging.")
                self.reconnect_offline_devices(devices)

                # Filter target serial if specified
                if self.target_serial:
                    target_available = self.target_serial in ready_devices
                    chosen_serial = self.target_serial if target_available else None
                else:
                    chosen_serial = ready_devices[0] if ready_devices else None

                if not chosen_serial:
                    now = time.time()
                    if self.is_connected:
                        if self.device_missing_since is None:
                            self.device_missing_since = now
                        if now - self.device_missing_since < DEVICE_MISSING_GRACE_SEC:
                            # brief USB hiccup: keep the tether state, the device may come back
                            time.sleep(self.poll_interval)
                            continue
                    self.device_missing_since = None
                    self.handle_disconnect()
                    time.sleep(self.poll_interval)
                    continue
                self.device_missing_since = None

                # 3. Connection state management
                if not self.is_connected or self.current_serial != chosen_serial:
                    self.current_serial = chosen_serial
                    success = self.setup_headset_tether(chosen_serial)
                    if success:
                        self.is_connected = True
                        self.setup_failures = 0
                        with self.relay_clients_lock:
                            if not self.relay_clients:
                                self.relay_no_client_since = time.time()  # give the new tunnel time to connect
                    else:
                        self.setup_failures += 1
                        time.sleep(2.0)
                        continue

                # 4. Active link health check
                if self.is_connected and time.time() - self.last_health_check >= HEALTH_CHECK_INTERVAL_SEC:
                    self.last_health_check = time.time()
                    if self.health_check_says_dead(self.check_tunnel_health(chosen_serial)):
                        log_warn("Tether link is down. Re-establishing...")
                        self.handle_disconnect()
                        time.sleep(1.0)
                        continue
                    if not self.active_native_mode and self.relay_has_lost_client():
                        if not self.relay_soft_repair_done:
                            # the headset app reconnects by itself: restore the tunnel first, without restarting it
                            log_warn(f"No device connected to the relay for {RELAY_NO_CLIENT_TIMEOUT_SEC:.0f}s. Restoring the adb reverse tunnel...")
                            self.run_adb(["-s", chosen_serial, "reverse", "localabstract:gnirehtet", f"tcp:{self.port}"])
                            self.relay_soft_repair_done = True
                            with self.relay_clients_lock:
                                self.relay_no_client_since = time.time()
                        else:
                            log_warn("Still no device connected to the relay. Restarting the headset app...")
                            self.relay_soft_repair_done = False
                            self.force_app_restart = True
                            self.handle_disconnect()
                            time.sleep(1.0)
                            continue

                # 5. In ADB reverse fallback, switch back to native USB once it can come up
                if self.is_connected and not self.active_native_mode:
                    self.try_switch_back_to_native(chosen_serial)

                time.sleep(self.poll_interval)

            except Exception as e:
                log_error(f"Supervisor error: {e}")
                time.sleep(2.0)

    def shutdown(self):
        """Clean shutdown handler."""
        self.running = False
        log_info("Shutting down supervisor...")
        if self.current_serial:
            self.teardown_headset_tether(self.current_serial)
        self.stop_relay_server()
        log_success("Supervisor exited cleanly.")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Gnirehtet Auto-Recovery Watchdog & Supervisor",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("-s", "--serial", help="Specific device serial (defaults to auto-detecting first device)")
    parser.add_argument("-p", "--port", type=int, default=DEFAULT_PORT, help="Relay server port")
    parser.add_argument(
        "--mode", choices=[MODE_AUTO, MODE_NATIVE, MODE_ADB], default=MODE_AUTO,
        help="auto: native USB network link (Windows, administrator), falling back to the ADB reverse relay; "
             "native: native USB only; adb: ADB reverse relay only",
    )
    parser.add_argument("--native", "--ncm", dest="mode", action="store_const", const=MODE_NATIVE, help="Same as --mode native")
    parser.add_argument("--legacy", "--adb-only", dest="mode", action="store_const", const=MODE_ADB, help="Same as --mode adb")
    # launcher flags (run_watchdog.cmd): --no-elevate starts without administrator rights (native USB disabled);
    # --elevated marks the relaunched, elevated instance
    parser.add_argument("--no-elevate", action="store_true", help="run_watchdog.cmd: do not ask for administrator rights (native USB disabled)")
    parser.add_argument("--elevated", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--adb", help="Path to adb executable (defaults to auto-detect)")
    parser.add_argument("--java", help="Path to java executable (defaults to auto-detect)")
    parser.add_argument("--jar", help="Path to gnirehtet.jar (defaults to auto-detect)")
    parser.add_argument("--jvm-args", help="Custom JVM arguments (e.g. '-XX:+UseZGC -Xms1g -Xmx1g')")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose relay and packet activity logging")
    parser.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL, help="Device polling interval (seconds)")
    return parser.parse_args()


def main():
    args = parse_args()
    jvm_args = args.jvm_args.split() if args.jvm_args else None

    supervisor = GnirehtetSupervisor(
        port=args.port,
        serial=args.serial,
        adb_path=args.adb,
        java_path=args.java,
        jar_path=args.jar,
        jvm_args=jvm_args,
        poll_interval=args.interval,
        mode=args.mode,
        verbose=args.verbose,
    )
    if args.mode == MODE_NATIVE and supervisor.native_disabled_reason:
        log_error(f"--mode native: {supervisor.native_disabled_reason}.")
        sys.exit(1)

    def sig_handler(sig, frame):
        supervisor.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    try:
        supervisor.supervisor_loop()
    except KeyboardInterrupt:
        supervisor.shutdown()


if __name__ == "__main__":
    main()
