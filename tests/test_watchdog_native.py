"""Unit tests for the native USB (CDC-NCM) logic of the watchdog. Run: python -m pytest tests"""

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import gnirehtet_watchdog as wd  # noqa: E402
import ncm_windows  # noqa: E402

# Real outputs captured from a Quest 3 (Android 14)
DUMPSYS_ETHERNET = """Current Ethernet state:
  EthernetTracker
  Ethernet State: enabled
  Ethernet interface name filter: ((eth\\d)|(usb\\d))
  Interface used for tethering: usb0
"""
IP_LINK = (
    "1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 qdisc noqueue state UNKNOWN\\    link/loopback 00:00:00:00:00:00\n"
    "7: gretap0@NONE: <BROADCAST,MULTICAST> mtu 1462 qdisc noop state DOWN\\    link/ether 00:00:00:00:00:00\n"
    "15: wlan0: <BROADCAST,MULTICAST> mtu 1500 qdisc noop state DOWN\\    link/ether 78:c4:fa:c9:d7:a6\n"
    "20: usb0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc pfifo_fast state UP\\    link/ether ce:2a:af:52:09:21\n"
)
IP_ADDR_USB0 = "20: usb0    inet 192.168.137.120/24 brd 192.168.137.255 scope global usb0\\       valid_lft forever"


def test_parse_ipv4_addr():
    assert wd.parse_ipv4_addr(IP_ADDR_USB0) == "192.168.137.120"
    assert wd.parse_ipv4_addr("20: usb0    inet 169.254.3.4/16 scope link usb0") is None
    assert wd.parse_ipv4_addr("") is None


def test_usb_functions_include_ncm():
    assert wd.usb_functions_include_ncm("ncm")
    assert wd.usb_functions_include_ncm("mtp,ncm\n")
    assert not wd.usb_functions_include_ncm("")
    assert not wd.usb_functions_include_ncm("mtp")


def test_ethernet_filter():
    f = wd.parse_ethernet_iface_filter(DUMPSYS_ETHERNET)
    assert f == "((eth\\d)|(usb\\d))"
    assert wd.ethernet_filter_matches(f, "usb0")
    assert wd.ethernet_filter_matches(f, "eth1")
    assert not wd.ethernet_filter_matches(f, "ncm0")
    assert not wd.ethernet_filter_matches(f, "usb10")
    assert wd.parse_ethernet_iface_filter("Can't find service: ethernet") is None
    assert not wd.ethernet_filter_matches("((", "usb0")


def test_find_native_ifaces():
    assert wd.find_native_ifaces(IP_LINK) == ["usb0"]
    assert wd.find_native_ifaces("21: ncm0: <UP> mtu 1500\n20: usb0: <UP> mtu 1500") == ["usb0", "ncm0"]
    assert wd.find_native_ifaces("15: wlan0: <UP>") == []


def test_same_subnet24():
    assert wd.same_subnet24("192.168.137.120", "192.168.137.1")
    assert not wd.same_subnet24("192.168.42.2", "192.168.137.1")


def test_pick_ncm_adapter_prefers_meta_and_up():
    adapters = ncm_windows.parse_adapters_json(
        '[{"Name":"Ethernet 5","Status":"Up","PnPDeviceID":"USB\\\\VID_18D1&PID_4EE1","ifIndex":7},'
        '{"Name":"Ethernet 3","Status":"Disconnected","PnPDeviceID":"USB\\\\VID_2833&PID_5018&MI_03","ifIndex":55},'
        '{"Name":"Ethernet 4","Status":"Up","PnPDeviceID":"USB\\\\VID_2833&PID_5018&MI_03","ifIndex":56}]'
    )
    assert ncm_windows.pick_ncm_adapter(adapters)["Name"] == "Ethernet 4"
    single = ncm_windows.parse_adapters_json('{"Name":"Ethernet 3","Status":"Up","ifIndex":55}')
    assert ncm_windows.pick_ncm_adapter(single)["ifIndex"] == 55
    assert ncm_windows.pick_ncm_adapter(ncm_windows.parse_adapters_json("")) is None
    assert ncm_windows.parse_adapters_json("not json") == []


# ---------------------------------------------------------------- state machine with a fake device / PC


class FakeHeadset:
    """Answers the adb commands the native link uses, like a Quest 3 does."""

    def __init__(self, functions="", lease="192.168.137.120", internet=True, dhcp_works=lambda: True,
                 on_reenumerate=lambda: None):
        self.functions = functions
        self.on_reenumerate = on_reenumerate  # the PC sees the USB network adapter (re)appear
        self.usb_resets = 0
        self.dhcp_works = dhcp_works  # whether the PC answers DHCP requests
        self.lease = lease  # address the headset gets once ICS serves DHCP
        self.has_lease = False
        self.internet = internet
        self.vpn_up = False
        self.kicks = 0
        self.commands = []

    def run_adb(self, args, timeout=None, merge_output=False):
        cmd = " ".join(args[2:]) if args[:1] == ["-s"] else " ".join(args)
        self.commands.append(cmd)
        if cmd == "shell svc usb getFunctions":
            return 0, self.functions
        if cmd == "shell svc usb setFunctions ncm":
            if self.functions != "ncm":
                self.on_reenumerate()
            self.functions = "ncm"
            return 0, "setCurrentFunctions opId:1"
        if cmd == "shell svc usb resetUsbGadget":
            self.usb_resets += 1
            self.functions = ""
            self.has_lease = False
            return 0, ""
        if cmd == "wait-for-device":
            return 0, ""
        if cmd == "shell dumpsys ethernet":
            return 0, DUMPSYS_ETHERNET
        if cmd == "shell ip -o link":
            return 0, IP_LINK if self.functions == "ncm" else ""
        if cmd.startswith("shell cmd ethernet set-ip-configuration"):
            self.kicks += 1
            self.has_lease = self.dhcp_works()
            return 0, "written"
        if cmd.startswith("shell ip -o -4 addr show"):
            return 0, IP_ADDR_USB0.replace("192.168.137.120", self.lease) if self.has_lease else ""
        if cmd.startswith("shell ping"):
            return (0, "1 packets transmitted, 1 received, 0% packet loss") if self.internet else (1, "100% packet loss")
        if cmd == "shell ip -o -4 addr":
            return 0, "30: tun0    inet 10.0.0.2/32" if self.vpn_up else ""
        if cmd == "shell am force-stop com.genymobile.gnirehtet":
            self.vpn_up = False
            return 0, ""
        return 0, ""


@pytest.fixture
def pc(monkeypatch):
    """Fake Windows host: admin, one UsbNcm adapter, ICS enabled on demand."""
    # stale: ICS reports sharing as on but its DHCP server does not answer (after a Windows restart)
    # reset_code / reset_fixes: what a reset (ICS service restart) returns, and whether it fixes ICS anyway
    state = {"ics": False, "ics_code": ncm_windows.ICS_OK, "adapter": True, "stale": False, "resets": 0,
             "reset_code": None, "reset_fixes": True,
             # deaf: Windows does not answer on the adapter until it sees it (re)appear (after a PC restart)
             "deaf": False, "hardened": 0}
    monkeypatch.setattr(ncm_windows, "is_windows", lambda: True)
    monkeypatch.setattr(ncm_windows, "is_admin", lambda: True)
    monkeypatch.setattr(
        ncm_windows, "find_ncm_adapter",
        lambda: {"Name": "Ethernet 3", "ifIndex": 55, "Status": "Up"} if state["adapter"] else None,
    )
    monkeypatch.setattr(ncm_windows, "harden_adapter", lambda i: state.__setitem__("hardened", state["hardened"] + 1))
    monkeypatch.setattr(ncm_windows, "ensure_private_profile", lambda i: None)
    monkeypatch.setattr(ncm_windows, "ensure_firewall", lambda: True)
    monkeypatch.setattr(ncm_windows, "ics_is_active", lambda i: state["ics"])

    def run_ics_script(if_index, check_only=False, reset=False, timeout=None):
        if reset:
            state["resets"] += 1
            if state["reset_code"] is not None:
                if state["reset_fixes"]:
                    state["ics"], state["stale"] = True, False
                return state["reset_code"], "TIMEOUT"
        if state["ics_code"] == ncm_windows.ICS_OK:
            state["ics"] = True
            if reset:
                state["stale"] = False
        return state["ics_code"], "done"

    monkeypatch.setattr(ncm_windows, "run_ics_script", run_ics_script)
    monkeypatch.setattr(ncm_windows, "adapter_ipv4_addresses", lambda i: [ncm_windows.ICS_HOST_IP] if state["ics"] else [])
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(wd, "NATIVE_LEASE_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(wd, "NATIVE_ADAPTER_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(wd, "NATIVE_LEASE_BEFORE_ICS_RESET_SEC", 0.05)
    return state


def dhcp_works(pc):
    return lambda: pc["ics"] and not pc["stale"] and not pc["deaf"]


def replugs_fix(pc):
    return lambda: pc.__setitem__("deaf", False)


def make_supervisor(headset, mode=wd.MODE_AUTO):
    sup = wd.GnirehtetSupervisor(mode=mode, jvm_args=[])
    sup.run_adb = headset.run_adb
    sup.stop_relay_server = lambda: None
    sup.start_relay_server = lambda: None
    sup.ensure_apk_up_to_date = lambda serial: None
    return sup


def test_native_comes_up_end_to_end(pc):
    headset = FakeHeadset()
    sup = make_supervisor(headset)
    assert sup.setup_headset_tether("Q3")
    assert sup.active_native_mode
    assert sup.native_iface == "usb0"
    assert sup.native_headset_ip == "192.168.137.120"
    assert sup.native_pc_ip == ncm_windows.ICS_HOST_IP
    assert pc["ics"]
    assert "shell svc usb setFunctions ncm" in headset.commands
    # ICS was just enabled: the headset is asked to request an address immediately
    assert any(c.startswith("shell cmd ethernet set-ip-configuration usb0") for c in headset.commands)
    # no VPN in native mode
    assert "shell am force-stop com.genymobile.gnirehtet" in headset.commands
    assert not any("GnirehtetActivity" in c for c in headset.commands)
    assert sup.check_tunnel_health("Q3") is True


def test_ics_conflict_falls_back_to_adb(pc):
    pc["ics_code"] = ncm_windows.ICS_CONFLICT
    headset = FakeHeadset()
    sup = make_supervisor(headset)
    headset.vpn_up = True  # keep_vpn path: the relay fallback succeeds without starting the app
    assert sup.setup_headset_tether("Q3")
    assert not sup.active_native_mode
    assert sup.native_retry_at > time.monotonic()
    assert sup.ics_conflict_reported


def test_no_internet_is_not_reported_as_native(pc):
    headset = FakeHeadset(internet=False)
    sup = make_supervisor(headset, mode=wd.MODE_NATIVE)
    assert not sup.setup_headset_tether("Q3")
    assert not sup.active_native_mode
    # native-only mode: waits for the retry, never starts the VPN
    assert not sup.setup_headset_tether("Q3")
    assert not any("GnirehtetActivity" in c for c in headset.commands)


def test_unsupported_device_uses_adb(pc):
    headset = FakeHeadset()
    sup = make_supervisor(headset)
    headset_run = headset.run_adb

    def run_adb(args, timeout=None, merge_output=False):
        if args[-1] == "dumpsys ethernet":
            return 0, "Current Ethernet state:\n  Ethernet interface name filter: eth\\d\n"
        return headset_run(args, timeout, merge_output)

    sup.run_adb = run_adb
    headset.vpn_up = True
    assert sup.setup_headset_tether("Q3")
    assert not sup.active_native_mode
    assert "Q3" in sup.native_unsupported_serials
    assert not sup.native_possible("Q3")


def test_switch_back_to_native(pc):
    pc["ics_code"] = ncm_windows.ICS_ERROR
    headset = FakeHeadset()
    sup = make_supervisor(headset)
    headset.vpn_up = True
    assert sup.setup_headset_tether("Q3")
    sup.is_connected = True
    assert not sup.active_native_mode
    # ICS works now and the retry is due
    pc["ics_code"] = ncm_windows.ICS_OK
    sup.native_retry_at = 0.0
    sup.try_switch_back_to_native("Q3")
    assert sup.active_native_mode
    assert not headset.vpn_up


def test_native_disabled_without_admin(monkeypatch):
    monkeypatch.setattr(ncm_windows, "is_windows", lambda: True)
    monkeypatch.setattr(ncm_windows, "is_admin", lambda: False)
    sup = wd.GnirehtetSupervisor(mode=wd.MODE_AUTO, jvm_args=[])
    assert "administrator" in sup.native_disabled_reason
    assert sup.relay_needed()
    assert wd.GnirehtetSupervisor(mode=wd.MODE_ADB, jvm_args=[]).native_disabled_reason


def test_health_reapplies_ics(pc):
    headset = FakeHeadset()
    sup = make_supervisor(headset)
    assert sup.setup_headset_tether("Q3")
    pc["ics"] = False  # e.g. after a Windows network change
    sup.last_native_pc_check = 0.0
    assert sup.check_tunnel_health("Q3") is True
    assert pc["ics"]
    pc["adapter"] = False
    sup.last_native_pc_check = 0.0
    assert sup.check_tunnel_health("Q3") is False


def test_stale_ics_after_windows_restart_is_reset(pc):
    # ICS says it is on (so it is not re-applied), but its DHCP server does not answer until reset
    pc["ics"] = True
    pc["stale"] = True
    headset = FakeHeadset(dhcp_works=dhcp_works(pc))
    sup = make_supervisor(headset)
    assert sup.setup_headset_tether("Q3")
    assert sup.active_native_mode
    assert pc["resets"] == 1
    assert sup.native_headset_ip == "192.168.137.120"


def test_working_ics_is_not_reset(pc):
    pc["ics"] = True
    headset = FakeHeadset(dhcp_works=dhcp_works(pc))
    sup = make_supervisor(headset)
    assert sup.setup_headset_tether("Q3")
    assert sup.active_native_mode
    assert pc["resets"] == 0
    # the headset is asked for an address right away, without waiting for its DHCP backoff
    assert headset.kicks == 1


def test_no_lease_even_after_reset_falls_back(pc):
    pc["ics"] = True
    headset = FakeHeadset(dhcp_works=lambda: False)
    sup = make_supervisor(headset)
    headset.vpn_up = True
    assert sup.setup_headset_tether("Q3")
    assert not sup.active_native_mode
    assert pc["resets"] == 1
    assert sup.native_retry_at > time.monotonic()


def test_reset_timeout_after_ics_was_fixed_still_comes_up(pc):
    # restarting a hung ICS service is slow: the script may time out after having fixed ICS
    pc["ics"] = True
    pc["stale"] = True
    pc["reset_code"] = -1
    headset = FakeHeadset(dhcp_works=dhcp_works(pc))
    sup = make_supervisor(headset)
    assert sup.setup_headset_tether("Q3")
    assert sup.active_native_mode


def test_failed_reset_falls_back(pc):
    pc["ics"] = True
    pc["stale"] = True
    pc["reset_code"] = ncm_windows.ICS_ERROR
    pc["reset_fixes"] = False
    headset = FakeHeadset(dhcp_works=dhcp_works(pc))
    sup = make_supervisor(headset)
    headset.vpn_up = True
    assert sup.setup_headset_tether("Q3")
    assert not sup.active_native_mode
    assert pc["resets"] == 1


def test_headset_already_in_network_mode_is_replugged_at_launch(pc):
    # PC restarted with the headset left in network mode: nothing re-enumerates on its own
    pc["ics"] = True
    pc["deaf"] = True
    headset = FakeHeadset(functions="ncm", dhcp_works=dhcp_works(pc), on_reenumerate=replugs_fix(pc))
    sup = make_supervisor(headset)
    assert sup.setup_headset_tether("Q3")
    assert sup.active_native_mode
    assert headset.usb_resets == 1
    assert pc["resets"] == 0  # no ICS service restart needed


def test_replug_only_once_per_run_at_launch(pc):
    pc["ics"] = True
    headset = FakeHeadset(functions="ncm", dhcp_works=dhcp_works(pc), on_reenumerate=replugs_fix(pc))
    sup = make_supervisor(headset)
    assert sup.bring_up_native("Q3")
    sup.active_native_mode = False
    assert sup.bring_up_native("Q3")
    assert headset.usb_resets == 1


def test_no_lease_replugs_before_restarting_ics(pc):
    pc["ics"] = True
    pc["deaf"] = True
    headset = FakeHeadset(functions="ncm", dhcp_works=dhcp_works(pc), on_reenumerate=replugs_fix(pc))
    sup = make_supervisor(headset)
    sup.native_replugged_serials.add("Q3")  # not the first attempt of this run
    assert sup.setup_headset_tether("Q3")
    assert sup.active_native_mode
    assert headset.usb_resets == 1
    assert pc["resets"] == 0
    # the network profile is set Private again after the adapter re-appeared
    assert pc["hardened"] == 2
