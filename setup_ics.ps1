<#
.SYNOPSIS
    Enables Windows Internet Connection Sharing (ICS) from the PC's internet connection to the
    Quest USB (UsbNcm) network adapter. Must be run from an elevated session (e.g. via setup_ics.cmd).

.DESCRIPTION
    Used interactively through setup_ics.cmd, and non-interactively by gnirehtet_watchdog.py.

    Exit codes:
      0  ICS is (now) active from the internet connection to the headset adapter
      1  error
      2  -CheckOnly: ICS is not configured for the headset adapter
      3  another connection already receives the shared internet (a second private connection);
         nothing was changed (run setup_ics.cmd once to confirm replacing it, or pass -Force)
      4  not running as administrator
#>

param(
    # Name of the internet connection to share; auto-detected from the default route if empty
    [string]$InternetName = "",
    # Name of the headset connection; auto-detected (UsbNcm adapter) if empty
    [string]$HeadsetName = "",
    # Interface index of the headset adapter (takes precedence over -HeadsetName)
    [int]$HeadsetIfIndex = 0,
    # Replace sharing on other connections without asking for confirmation
    [switch]$Force,
    # Never prompt (for use by the watchdog)
    [switch]$NonInteractive,
    # Only report whether ICS is configured for the headset adapter (exit 0 or 2); change nothing
    [switch]$CheckOnly,
    # Restart the Windows ICS service first, then (re-)enable sharing. After a Windows restart the ICS service
    # can hang: it reports sharing as enabled but serves no addresses, and cannot even be stopped normally.
    [switch]$Reset
)

function Write-Info($msg, $color = "Gray") {
    Write-Host $msg -ForegroundColor $color
}

# Restarts the ICS service (SharedAccess). A hung service does not stop when asked: its process is then ended,
# but only if it hosts nothing else. Returns $true once the service runs again.
function Restart-IcsService {
    $svc = Get-Service SharedAccess -ErrorAction SilentlyContinue
    if (-not $svc) { return $false }
    if ($svc.Status -ne 'Stopped') {
        try { Stop-Service SharedAccess -Force -NoWait -ErrorAction Stop } catch {}
        $deadline = (Get-Date).AddSeconds(15)
        while ((Get-Service SharedAccess).Status -ne 'Stopped' -and (Get-Date) -lt $deadline) {
            Start-Sleep -Milliseconds 500
        }
        if ((Get-Service SharedAccess).Status -ne 'Stopped') {
            $procId = (Get-CimInstance Win32_Service -Filter "Name='SharedAccess'").ProcessId
            if ($procId) {
                $others = @(Get-CimInstance Win32_Service -Filter "ProcessId=$procId" | Where-Object { $_.Name -ne 'SharedAccess' })
                if ($others.Count -gt 0) {
                    Write-Info "[ERROR] The ICS service does not stop and shares its process with other services; restart Windows." Red
                    return $false
                }
                Write-Info "The ICS service does not stop; ending its process." Yellow
                Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
            }
        }
    }
    # Right after its process was ended, the service may refuse to start for a moment: retry
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        try { Start-Service SharedAccess -ErrorAction Stop } catch {}
        if ((Get-Service SharedAccess).Status -eq 'Running') { return $true }
        Start-Sleep -Seconds 2
    }
    return $false
}

function Exit-With($code) {
    if (-not $NonInteractive -and $code -ne 0 -and -not $CheckOnly) {
        Read-Host "Press Enter to exit"
    }
    exit $code
}

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Info "[ERROR] This script requires Administrator rights." Red
    Write-Info "Launch 'setup_ics.cmd' (it asks for elevation) or right-click it and select 'Run as administrator'." Yellow
    Exit-With 4
}

if (-not $NonInteractive -and -not $CheckOnly) {
    Write-Info "==========================================================" Cyan
    Write-Info "   Windows Internet Connection Sharing (ICS) Setup        " Cyan
    Write-Info "==========================================================" Cyan
}

# 1. Resolve the headset adapter
$headset = $null
if ($HeadsetIfIndex -gt 0) {
    $headset = Get-NetAdapter -InterfaceIndex $HeadsetIfIndex -ErrorAction SilentlyContinue
} elseif ($HeadsetName) {
    $headset = Get-NetAdapter -Name $HeadsetName -ErrorAction SilentlyContinue
}
if (-not $headset) {
    $headset = Get-NetAdapter -ErrorAction SilentlyContinue |
        Where-Object { $_.InterfaceDescription -match "UsbNcm" } |
        Sort-Object @{ Expression = { $_.Status -eq "Up" }; Descending = $true } |
        Select-Object -First 1
}
if (-not $headset) {
    Write-Info "[ERROR] Could not find the Quest USB (UsbNcm) network adapter." Red
    Write-Info "Make sure the headset is plugged in and in USB network (NCM) mode." Yellow
    Exit-With 1
}

# 2. Resolve the internet adapter: the given name, else the lowest-metric default route that is not the headset
$internet = $null
if ($InternetName) {
    $internet = Get-NetAdapter -Name $InternetName -ErrorAction SilentlyContinue
}
if (-not $internet) {
    $route = Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue |
        Where-Object { $_.InterfaceIndex -ne $headset.ifIndex } |
        Sort-Object { $_.RouteMetric + (Get-NetIPInterface -InterfaceIndex $_.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue).InterfaceMetric } |
        Select-Object -First 1
    if ($route) {
        $internet = Get-NetAdapter -InterfaceIndex $route.InterfaceIndex -ErrorAction SilentlyContinue
    }
}
if (-not $internet) {
    Write-Info "[ERROR] Could not find the PC's internet connection (no default route)." Red
    Exit-With 1
}

# 3. With -Reset, restart the ICS service before touching any sharing setting (those calls hang on a hung service)
if ($Reset) {
    Write-Info "Restarting the Windows Internet Connection Sharing service..." Yellow
    if (-not (Restart-IcsService)) {
        Write-Info "[ERROR] Could not restart the Windows Internet Connection Sharing service (SharedAccess)." Red
        Exit-With 1
    }
}

# 4. Map both adapters to their ICS connections (matched by interface GUID, never by name)
regsvr32 /s hnetcfg.dll
$netShare = New-Object -ComObject HNetCfg.HNetShare

$pubConn = $null
$privConn = $null
$others = @()
foreach ($conn in $netShare.EnumEveryConnection) {
    try {
        $props = $netShare.NetConnectionProps.Invoke($conn)
        $guid = [string]$props.Guid
        if ($guid -ieq [string]$internet.InterfaceGuid) {
            $pubConn = $conn
        } elseif ($guid -ieq [string]$headset.InterfaceGuid) {
            $privConn = $conn
        } else {
            $cfg = $netShare.INetSharingConfigurationForINetConnection.Invoke($conn)
            if ($cfg.SharingEnabled) {
                $others += [pscustomobject]@{ Name = $props.Name; Config = $cfg; Type = $cfg.SharingConnectionType }
            }
        }
    } catch {}
}
if (-not $pubConn -or -not $privConn) {
    Write-Info "[ERROR] Windows does not list '$($internet.Name)' or '$($headset.Name)' as a shareable connection." Red
    Exit-With 1
}

$pubCfg = $netShare.INetSharingConfigurationForINetConnection.Invoke($pubConn)
$privCfg = $netShare.INetSharingConfigurationForINetConnection.Invoke($privConn)
# SharingConnectionType: 0 = public (internet side), 1 = private (receives the shared internet)
$pubOk = $pubCfg.SharingEnabled -and $pubCfg.SharingConnectionType -eq 0
$privOk = $privCfg.SharingEnabled -and $privCfg.SharingConnectionType -eq 1
$looksOk = $pubOk -and $privOk

if ($CheckOnly) {
    if ($looksOk -and $others.Count -eq 0) {
        Write-Info "ICS active: '$($internet.Name)' -> '$($headset.Name)'"
        exit 0
    }
    Write-Info "ICS not configured: '$($internet.Name)' -> '$($headset.Name)'"
    exit 2
}

if (-not $NonInteractive) {
    Write-Info "Sharing Internet from: '$($internet.Name)'" Green
    Write-Info "Target Headset adapter: '$($headset.Name)'" Green
}

# 5. Windows allows a single shared pair. A connection shared as public elsewhere is just a previous
#    internet connection (e.g. Wi-Fi before switching to Ethernet): replace it. Another connection shared
#    as private means another device receives the shared internet: never take it away silently.
$otherPrivate = @($others | Where-Object { $_.Type -eq 1 })
if ($otherPrivate.Count -gt 0 -and -not $Force) {
    $names = ($otherPrivate | ForEach-Object { "'$($_.Name)'" }) -join ", "
    if ($NonInteractive) {
        Write-Info "[CONFLICT] Internet sharing currently goes to $names. Run setup_ics.cmd once to move it to the headset." Yellow
        exit 3
    }
    Write-Info "[WARN] Internet Connection Sharing currently goes to $names." Yellow
    Write-Info "       Windows supports only one shared connection, so it will be moved to the headset." Yellow
    $answer = Read-Host "Continue? [y/N]"
    if ($answer -notmatch '^(y|yes)$') {
        Write-Info "Aborted, nothing was changed." Yellow
        exit 3
    }
}
foreach ($other in $others) {
    try {
        $other.Config.DisableSharing()
        Write-Info "Disabled sharing on '$($other.Name)'." Yellow
    } catch {
        Write-Info "[ERROR] Could not disable sharing on '$($other.Name)': $($_.Exception.Message)" Red
        Exit-With 1
    }
}

# 6. Our own two connections: reset them only if they are not already shared the right way
if ($pubCfg.SharingEnabled -and -not $pubOk) { try { $pubCfg.DisableSharing() } catch {} }
if ($privCfg.SharingEnabled -and -not $privOk) { try { $privCfg.DisableSharing() } catch {} }

if (-not ($pubOk -and $privOk)) {
    Start-Sleep -Milliseconds 800
    try {
        if (-not $pubOk) { $pubCfg.EnableSharing(0) }
        if (-not $privOk) { $privCfg.EnableSharing(1) }
    } catch {
        Write-Info "[ERROR] Failed to enable Internet Connection Sharing: $($_.Exception.Message)" Red
        Exit-With 1
    }
}

# 7. Ensure the Windows SharedAccess (ICS) service is enabled and running, and survives reboots
Set-Service -Name SharedAccess -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service -Name SharedAccess -ErrorAction SilentlyContinue
$regPath = "HKLM:\Software\Microsoft\Windows\CurrentVersion\SharedAccess"
if (Test-Path $regPath) {
    Set-ItemProperty -Path $regPath -Name "EnableRebootPersistConnection" -Value 1 -ErrorAction SilentlyContinue
}

Write-Info "[SUCCESS] Internet Connection Sharing is active: '$($internet.Name)' -> '$($headset.Name)'." Green
if (-not $NonInteractive) {
    Write-Info "Start the watchdog (run_watchdog.cmd) to bring up the headset's USB network link." Green
    Write-Host ""
}
exit 0
