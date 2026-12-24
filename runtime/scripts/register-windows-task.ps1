<#
.SYNOPSIS
  Register windowless Windows Task Scheduler background services for wechat-kit
  (`wx protocol serve` + `wx daemon run`) using current user permissions (no admin required).
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File runtime\scripts\register-windows-task.ps1 -Install
  powershell -ExecutionPolicy Bypass -File runtime\scripts\register-windows-task.ps1 -Status
  powershell -ExecutionPolicy Bypass -File runtime\scripts\register-windows-task.ps1 -Uninstall
#>
param(
    [switch]$Install,
    [switch]$Uninstall,
    [switch]$Status,
    [string]$PythonwBin = "",
    [string]$DbPath = "$env:USERPROFILE\.wechat-kit\runtime\inbox.db"
)

$ErrorActionPreference = "Stop"
$ProtocolTask = "WeChatKit-ProtocolBridge"
$DaemonTask = "WeChatKit-InboxDaemon"

function Resolve-Pythonw {
    if ($PythonwBin -and (Test-Path $PythonwBin)) { return $PythonwBin }
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $py = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($py) {
        $cand = Join-Path (Split-Path $py.Source -Parent) "pythonw.exe"
        if (Test-Path $cand) { return $cand }
        return $py.Source
    }
    throw "Could not locate pythonw.exe or python.exe in PATH."
}

if ($Status) {
    foreach ($t in @($ProtocolTask, $DaemonTask)) {
        $info = Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
        if ($info) {
            Write-Host ("{0}: State={1}" -f $t, $info.State)
        } else {
            Write-Host ("{0}: Not installed" -f $t)
        }
    }
    exit 0
}

if ($Uninstall) {
    foreach ($t in @($ProtocolTask, $DaemonTask)) {
        if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $t -Confirm:$false
            Write-Host "Removed scheduled task: $t"
        }
    }
    exit 0
}

if ($Install) {
    $pyw = Resolve-Pythonw
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 0)
    $trigger = New-ScheduledTaskTrigger -AtLogOn

    $protoAction = New-ScheduledTaskAction -Execute $pyw -Argument "-m wechat_kit.main protocol serve --db-path `"$DbPath`""
    Register-ScheduledTask -TaskName $ProtocolTask -Action $protoAction -Trigger $trigger -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName $ProtocolTask

    $daemonAction = New-ScheduledTaskAction -Execute $pyw -Argument "-m wechat_kit.main daemon --db-path `"$DbPath`" run"
    Register-ScheduledTask -TaskName $DaemonTask -Action $daemonAction -Trigger $trigger -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName $DaemonTask

    Write-Host "Installed and started $ProtocolTask and $DaemonTask using $pyw"
    exit 0
}

Write-Host "Usage: register-windows-task.ps1 [-Install | -Status | -Uninstall]"
