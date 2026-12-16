<div align="center">
  <img src="https://raw.githubusercontent.com/GRIMREAPER35487/Gnirehtet-Continued/master/.github/banner.png" alt="Gnirehtet Continued" width="100%" />
</div>

<br/>

# Gnirehtet Continued by Synthos

Give your Meta Quest (or Android device) your PC's internet connection over the USB cable, and keep it connected through unplugs, sleep and glitches. No root needed. Based on [Gnirehtet](https://github.com/Genymobile/gnirehtet) by Genymobile.

> [!TIP]
> ### Primarily Focused on VR Headsets & Continuous Wired Play
> This edition is specifically engineered for standalone and PCVR headsets (such as Meta Quest 2, Quest 3, Quest Pro, and Pico devices).
>
> Because of this, it is tuned for continuous high-bandwidth traffic.

---

## Two ways to connect

The watchdog picks the best one automatically.

| | **Native USB link** (default on Windows) | **ADB reverse relay** (fallback) |
|---|---|---|
| How it works | The cable becomes a real network connection; Windows shares your internet with it | A VPN app on the headset tunnels traffic through ADB to a relay on the PC |
| VPN on the headset | None | Yes (uses Android's only VPN slot) |
| PC can reach the headset | Yes (`192.168.137.x`) | No |
| Protocols | Everything | TCP and UDP over IPv4 |
| Needs | Windows, administrator rights, a device that supports it (tested: Quest 3) | Any OS, Java, Android 5.0+ |

If the native link can't come up, the watchdog uses the relay and keeps retrying native in the background, switching over (and stopping the VPN) once it works.

---

## Quick start

### 1. What you need
* **PC:** Windows 10/11 for the native link (Linux and macOS use the relay), **Python 3.8+**, and **Java 17+** for the relay fallback (Java 21 or 25 recommended).
* **ADB:** [Android Platform Tools](https://developer.android.com/tools/releases/platform-tools), on your `PATH` or in the standard Android SDK folder.
* **Headset:** Developer Mode / **USB debugging enabled**.

### 2. Get it
Download `gnirehtet-continued-<version>.zip` from the [latest release](https://github.com/GRIMREAPER35487/Gnirehtet-Continued/releases/latest) and unzip it anywhere.

### 3. Run it
* **Windows:** double-click **`run_watchdog.cmd`** and accept the administrator prompt (the native link needs it to set up internet sharing). Declining is fine: you get the relay instead.
* **Linux / macOS:** `./run_watchdog.sh`

Plug in the headset. The first time, put it on and accept **Allow USB debugging**. When it's connected you'll see:

```text
[OK] Native USB link active on [2G97...]: headset 192.168.137.60 on usb0, PC 192.168.137.1 ('Ethernet 3'). No VPN or relay in the path.
```

or, with the relay:

```text
[OK] Tether active on [2G97...] via the ADB reverse relay.
```

Leave the window open. The watchdog keeps the connection alive and restores it after unplugs, sleep or network changes.

---

## How it works

### Native USB link
1. The watchdog switches the headset's USB port to network mode (USB CDC-NCM). Windows shows a new **"UsbNcm Host Device"** network adapter.
2. It turns on **Windows Internet Connection Sharing (ICS)** from your internet connection to that adapter. Windows gives the adapter `192.168.137.1` and hands the headset an address.
3. Android manages the headset's `usb0` interface as a regular Ethernet network, so every app uses it.
4. The watchdog only reports success once the headset can reach the internet through the cable.
5. While connected, it checks the link every 5 seconds, and every 30 seconds checks that the adapter and ICS are still in place (re-enabling ICS if Windows turned it off).

### ADB reverse relay
1. Installs or updates `gnirehtet.apk` on the device.
2. Starts the Java relay (`gnirehtet.jar`) and an ADB reverse tunnel (`localabstract:gnirehtet` ↔ `tcp:31416`).
3. Starts the Gnirehtet VPN on the device, which sends all traffic through the tunnel to the relay.
4. If the tunnel drops, the device reconnects and the relay resumes its connections, so apps like Virtual Desktop survive short outages.

### What changes on your PC
The native link makes these changes, and leaves them in place when the watchdog stops:
* **ICS** is enabled from your internet connection to the headset adapter. To undo: `ncpa.cpl` → your internet adapter → Properties → Sharing → untick sharing.
* A **firewall rule** `Gnirehtet Quest USB` allows inbound connections from `192.168.137.0/24` (apps on the headset connecting to the PC). To remove it:
  ```powershell
  netsh advfirewall firewall delete rule name="Gnirehtet Quest USB"
  ```
* The headset adapter's network is set to **Private**, and Windows power saving is turned off for it.

On the headset, only the USB mode changes. It resets when you unplug the cable or reboot, and the watchdog sets it again on the next connect.

---

## Troubleshooting

| You see | What to do |
|---|---|
| `Native USB disabled: ... needs administrator rights` | Start `run_watchdog.cmd` and accept the administrator prompt. |
| `Internet Connection Sharing is already used by another connection` | Windows can share your internet with only one connection. Run **`setup_ics.cmd`** once to move it to the headset. |
| `Native USB is not supported on [...]` | Android on that device doesn't use the USB network interface. The relay is used instead; nothing to do. |
| `Device unauthorized!` | Put the headset on and accept **Allow USB debugging**. |
| `VPN did not come up` (relay) | Wake the headset and accept the VPN prompt. |
| `ADB command timed out` | ADB is slow to answer. With the native link, your connection isn't affected. |
| `Reconnecting the USB network link...` | Normal at launch: the watchdog resets the headset's USB link once, like replugging the cable, because after a PC restart Windows may not answer on the adapter until it sees it reappear. It does it again if the headset gets no address. |
| `Restarting the ICS service...` | The Windows ICS service can hang after a Windows restart (sharing shows as on, but the headset gets no address). The watchdog restarts it by itself if a USB reconnect didn't help. |
| No internet on the headset in native mode | Check that the PC itself is online, then run `setup_ics.cmd`: it restarts the Windows ICS service and re-applies sharing. |

`setup_ics.cmd` can always be run by hand: it finds the headset adapter and your internet connection automatically, restarts the Windows ICS service (even when it hangs) and re-applies sharing.

---

## Command-line options

Pass them to `run_watchdog.cmd` / `run_watchdog.sh`, or to `gnirehtet_watchdog.py` directly.

| Option | Meaning |
|---|---|
| `--mode auto` | Native USB link, relay as fallback **(default)** |
| `--mode native` (`--native`, `--ncm`) | Native USB link only, never the relay |
| `--mode adb` (`--legacy`, `--adb-only`) | Relay only |
| `--no-elevate` | `run_watchdog.cmd`: don't ask for administrator rights (relay only) |
| `-s`, `--serial SERIAL` | Use this device (default: the first one connected) |
| `-p`, `--port PORT` | Relay port (default: `31416`) |
| `--adb`, `--java`, `--jar PATH` | Custom paths (default: auto-detected) |
| `--jvm-args "ARGS"` | JVM arguments for the relay (default: ZGC when available) |
| `-v`, `--verbose` | Log relay and packet activity |
| `--interval SECONDS` | Device polling interval (default: `1.0`) |

Example:
```powershell
.\run_watchdog.cmd --mode adb --port 31417
```

---

## What's in the release

| File | Purpose |
|---|---|
| `run_watchdog.cmd` / `run_watchdog.sh` | Launchers |
| `gnirehtet_watchdog.py` | The watchdog (supervisor) |
| `ncm_windows.py` | Windows side of the native USB link (adapter, ICS, firewall) |
| `setup_ics.cmd` / `setup_ics.ps1` | Enable internet sharing for the headset by hand |
| `gnirehtet.jar` | Relay (fallback) |
| `gnirehtet.apk` | Headset VPN app (fallback; installed automatically) |

---

## Changes from upstream Gnirehtet

* **Native USB network link** with automatic relay fallback (v3).
* **Auto-recovery watchdog** that restores the connection after unplugs, sleep and ADB glitches, without restarting apps when it can avoid it.
* **Connection resume** in the relay, so open connections survive a short tunnel drop.
* **Java relay only:** the Rust relay was removed. The Java relay recovers cleanly from sudden drops, runs everywhere from one `.jar`, and uses ZGC on modern Java for sub-millisecond GC pauses.
* **Automatic setup:** finds `adb` and `java`, and installs or updates the APK.

---

## Building from source

Requires JDK 17, 21 or 25 (and the Android SDK for the app). See [DEVELOP.md](DEVELOP.md) for the architecture.

```powershell
# Relay -> relay-java/build/libs/gnirehtet.jar
cd relay-java
.\gradlew.bat assembleRelease

# Android app (from the repository root)
.\gradlew.bat assembleRelease

# Watchdog tests
python -m pytest tests
```
*(On Linux/macOS use `./gradlew`.)*

Pushing a `v*` tag builds everything in GitHub Actions and publishes the release zip.

---

## License & attribution

Licensed under the **Apache License, Version 2.0**. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

* **Original author:** [Genymobile](https://www.genymobile.com/) ([original repository](https://github.com/Genymobile/gnirehtet)), Copyright (C) 2017 Genymobile.
* **Continuation & modifications:** Copyright (C) 2026 Synthos.
