<div align="center">
  <img src="https://raw.githubusercontent.com/GRIMREAPER35487/Gnirehtet-Continued/master/.github/banner.png" alt="Gnirehtet Continued" width="100%" />
</div>

<br/>

# Gnirehtet Continued by Synthos

Reverse tethering over ADB for Android devices and Meta Quest headsets. Allows your device to use your computer's internet connection over USB without root access.

> [!TIP]
> ### Primarily Focused on VR Headsets & Continuous Wired Play
> This edition is specifically engineered for standalone and PCVR headsets (such as Meta Quest 2, Quest 3, Quest Pro, and Pico devices).
>
> Because of this, it is tuned for continuous high-bandwidth traffic.

---

## Changes in This Fork

* **Rock-Solid Automatic Link Recovery:** Standard batch scripts stop or hang when an ADB connection breaks. A Python supervisor (`gnirehtet_watchdog.py`) monitors device state, cleans up stale tunnels when the device sleeps or disconnects, and restores the reverse tether the moment it reconnects.
* **Java Relay Only:** The legacy Rust relay was removed in favor of the Java NIO implementation, which handles sudden socket drops without leaking port bindings or locking threads.
* **Automatic APK Installation:** Checks for the `com.genymobile.gnirehtet` package on connect and installs `gnirehtet.apk` automatically if it is not present.
* **Modern Java & ZGC:** Updated to build on modern JDKs (up to Java 25). Automatically applies `-XX:+UseZGC` when available to keep GC pauses minimal under heavy traffic.
* **Automatic Tool Discovery:** Finds `adb` and `java` in standard system paths (Android SDK, JDK installs, PATH) without requiring manual configuration.
* **Simple Launchers:** Includes `run_watchdog.cmd` for Windows and `run_watchdog.sh` for Linux/macOS.
* **Native USB Network Link (v3, Windows):** On headsets that support it (tested on Quest 3), the cable becomes a real network link shared through Windows Internet Connection Sharing: no VPN, no relay, and the PC can reach the headset directly. The ADB reverse relay remains as an automatic fallback.

---

## Why Java Over Rust?

Upstream Gnirehtet offered both Java and Rust versions of the desktop relay. We dropped Rust and kept Java because it is much more reliable for long VR sessions:

1. **Better Disconnect Recovery:**  
   ADB reverse tunnels drop frequently—whether from a cable bump, headset sleep, or random ADB transport glitches. With the Rust relay, sudden drops often locked up port 31416, forcing you to manually kill the process. The Java relay resets cleanly on disconnect without freezing the port.

2. **No GC Pauses with Modern Java:**  
   Concerns about Java usually come down to garbage collection stutter. On modern Java (17+), the Z Garbage Collector (`-XX:+UseZGC`) keeps pause times under a millisecond, so throughput stays smooth even under heavy VR traffic.

3. **Portability:**  
   A single `.jar` runs on Windows, Linux, and macOS without needing platform-specific compilers or native C runtime dependencies.

---

## Quick Start

### Requirements
* **Computer:** Windows, Linux, or macOS with **Python 3** and **Java 17+** (Java 21 or 25 recommended for low-latency ZGC).
* **ADB:** [Android Platform Tools](https://developer.android.com/tools/releases/platform-tools) installed and in your `PATH` or standard SDK directory.
* **Device:** Android 5.0+ or Meta Quest with **USB debugging enabled**.

### Running

* **Windows:** Run `run_watchdog.cmd` (or double-click it). It asks for administrator rights once, which the native USB network link needs. Decline (or pass `--no-elevate`) to use only the ADB reverse relay.
* **Linux / macOS:** Run `./run_watchdog.sh` (ADB reverse relay).

In the default `auto` mode, the supervisor:
1. Waits for a device over ADB.
2. **Native USB link (Windows, administrator):** switches the headset's USB port to network (NCM) mode, enables Windows Internet Connection Sharing (ICS) from the PC's internet connection to the headset's USB network adapter, waits for the headset to get an address (`192.168.137.x`), and checks that it reaches the internet through the cable.
3. **Fallback:** if the native link cannot come up, it installs `gnirehtet.apk` if needed, starts the Java relay, sets up the ADB reverse tunnel (`localabstract:gnirehtet` $\leftrightarrow$ `tcp:31416`) and launches the Android VPN client. It retries the native link in the background (with backoff) and switches over, stopping the VPN, once it works.
4. Continuously monitors link health and recovers automatically if the connection drops (unplug, sleep, Windows network changes).

---

## Native USB Network Link

The headset's USB port can act as a network adapter (USB CDC-NCM). Windows sees it as a **"UsbNcm Host Device"** adapter. Windows ICS gives that adapter `192.168.137.1`, hands out an address to the headset (DHCP), and routes its traffic to your internet connection. Android on the Quest manages the interface (`usb0`) as a regular Ethernet network, so every app uses it.

Compared to the ADB reverse relay:
* No VPN on the headset (the VPN slot stays free) and no relay process on the PC.
* Any protocol works (not only TCP/UDP over IPv4).
* The PC can open connections to the headset (`192.168.137.x`), and the link does not depend on ADB once it is up.

Requirements and notes:
* **Windows, with administrator rights** (ICS, adapter and firewall settings). `run_watchdog.cmd` asks for them once.
* **Device support:** Android must manage `usb0` as Ethernet. The Quest 3 does; other devices are detected automatically and use the ADB reverse relay instead.
* **ICS conflicts:** Windows shares a connection with a single other connection. If internet sharing currently goes to another connection, the watchdog does not take it over silently: run `setup_ics.cmd` once to move it to the headset.
* The watchdog adds a Windows Firewall rule (`Gnirehtet Quest USB`) that allows inbound connections from the headset subnet, for apps that connect from the headset to the PC.
* Unplugging the cable or rebooting the headset resets its USB mode; the watchdog switches it back to network mode when it reconnects.

`setup_ics.cmd` can also be run by hand to enable ICS for the headset adapter.

---

## Command-Line Options

Arguments can be passed to `run_watchdog.cmd` / `run_watchdog.sh` or directly to `gnirehtet_watchdog.py`:

```text
usage: gnirehtet_watchdog.py [-h] [-s SERIAL] [-p PORT] [--mode {auto,native,adb}]
                             [--native] [--legacy] [--no-elevate] [--adb ADB]
                             [--java JAVA] [--jar JAR] [--jvm-args JVM_ARGS]
                             [-v] [--interval INTERVAL]

options:
  -h, --help            Show this help message and exit
  -s, --serial SERIAL   Target specific device serial (default: auto-detects first device)
  -p, --port PORT       Relay server port (default: 31416)
  --mode {auto,native,adb}
                        auto: native USB network link, falling back to the ADB reverse relay (default)
                        native: native USB network link only; adb: ADB reverse relay only
  --native, --ncm       Same as --mode native
  --legacy, --adb-only  Same as --mode adb
  --no-elevate          run_watchdog.cmd: do not ask for administrator rights (native USB disabled)
  --adb ADB             Custom path to adb executable
  --java JAVA           Custom path to java executable
  --jar JAR             Custom path to gnirehtet.jar
  --jvm-args JVM_ARGS   Custom JVM arguments (e.g. '-XX:+UseZGC -Xms1g -Xmx1g')
  -v, --verbose         Verbose relay and packet activity logging
  --interval INTERVAL   Device polling interval in seconds (default: 1.0)
```

Example:
```powershell
.\run_watchdog.cmd --port 31416
```

---

## Building from Source

### Java Relay (`relay-java`)
Requires JDK 17, 21, or 25:

```powershell
cd relay-java
.\gradlew.bat assembleRelease
```
*(On Linux/macOS: `./gradlew assembleRelease`)*

The output JAR is generated at `relay-java/build/libs/gnirehtet.jar`.

### Android Client (`app`)
Can be built using Android Studio or the root Gradle wrapper with the Android SDK and NDK installed:

```powershell
.\gradlew.bat assembleRelease
```

---

## License & Attribution

This project is licensed under the **Apache License, Version 2.0**. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for details.

* **Original Author:** [Genymobile](https://www.genymobile.com/) ([Original Repository](https://github.com/Genymobile/gnirehtet)), Copyright (C) 2017 Genymobile.
* **Continuation & Modifications:** Copyright (C) 2026 Synthos.
