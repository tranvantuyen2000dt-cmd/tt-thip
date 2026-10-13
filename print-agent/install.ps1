$ErrorActionPreference = "Stop"

$Source = Split-Path -Parent $MyInvocation.MyCommand.Path
$Target = "C:\THIP-Print-Agent"

Write-Host ""
Write-Host "=============================================="
Write-Host " THIP PRINT AGENT - WINDOWS INSTALL"
Write-Host "=============================================="
Write-Host ""

New-Item `
    -ItemType Directory `
    -Path $Target `
    -Force |
Out-Null

Copy-Item `
    "$Source\THIP-Print-Agent.ps1" `
    "$Target\THIP-Print-Agent.ps1" `
    -Force

Copy-Item `
    "$Source\config.json" `
    "$Target\config.json" `
    -Force


Write-Host ""
Write-Host "=== MAY IN WINDOWS ==="

$printers = @(
    Get-CimInstance Win32_Printer |
    Select-Object Name,Default
)

$printers |
Format-Table -AutoSize


$default = (
    $printers |
    Where-Object Default |
    Select-Object -First 1
).Name


Write-Host ""
Write-Host "May in mac dinh: $default"
Write-Host ""


$receipt = Read-Host "Ten may in HOA DON (Enter = mac dinh)"

if ([string]::IsNullOrWhiteSpace($receipt)) {
    $receipt = $default
}


$kitchen = Read-Host "Ten may in BEP/BAR (Enter = cung may hoa don)"

if ([string]::IsNullOrWhiteSpace($kitchen)) {
    $kitchen = $receipt
}


$configPath = "$Target\config.json"

$config = Get-Content `
    $configPath `
    -Raw |
ConvertFrom-Json


$config.receipt_printer = $receipt
$config.kitchen_printer = $kitchen


$config |
ConvertTo-Json -Depth 5 |
Set-Content `
    $configPath `
    -Encoding UTF8


$taskName = "THIP Print Agent"

schtasks /Delete `
    /TN "$taskName" `
    /F `
    2>$null |
Out-Null


$command = (
    'powershell.exe -NoProfile -WindowStyle Hidden ' +
    '-ExecutionPolicy Bypass -File ' +
    '"C:\THIP-Print-Agent\THIP-Print-Agent.ps1"'
)


schtasks /Create `
    /SC ONLOGON `
    /TN "$taskName" `
    /TR "$command" `
    /RL HIGHEST `
    /F


Write-Host ""
Write-Host "Dang khoi dong Print Agent..."


Start-Process `
    powershell.exe `
    -WindowStyle Hidden `
    -ArgumentList @(
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        "C:\THIP-Print-Agent\THIP-Print-Agent.ps1"
    )


Write-Host ""
Write-Host "=============================================="
Write-Host " THIP PRINT AGENT INSTALLED"
Write-Host ""
Write-Host " Hoa don : $receipt"
Write-Host " Bep/Bar : $kitchen"
Write-Host ""
Write-Host " Log:"
Write-Host " C:\THIP-Print-Agent\agent.log"
Write-Host "=============================================="
