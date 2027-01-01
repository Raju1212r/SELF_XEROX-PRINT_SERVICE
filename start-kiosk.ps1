$ErrorActionPreference = "Stop"

Set-Location $PSScriptRoot
$env:KIOSK_PORT = "8001"

$python = $null
$pythonArgsPrefix = @()

foreach ($candidate in @(
    @{ Command = "py"; Args = @("-3.13") },
    @{ Command = "py"; Args = @("-3") },
    @{ Command = "python"; Args = @() }
)) {
    if (Get-Command $candidate.Command -ErrorAction SilentlyContinue) {
        $python = $candidate.Command
        $pythonArgsPrefix = $candidate.Args
        break
    }
}

if (-not $python) {
    Write-Host "Python was not found. Install Python 3.13 or newer, then run this launcher again."
    Read-Host "Press Enter to close"
    exit 1
}

Write-Host "Checking kiosk dependencies..."
& $python @pythonArgsPrefix "-m" "pip" "install" "-r" "requirements.txt"
if ($LASTEXITCODE -ne 0) {
    Write-Host "Dependency setup failed."
    Read-Host "Press Enter to close"
    exit 1
}

$appProcess = Start-Process -FilePath $python `
    -ArgumentList (($pythonArgsPrefix + @("app.py")) -join " ") `
    -WorkingDirectory $PSScriptRoot `
    -PassThru

$adminUrl = "http://127.0.0.1:8001/admin"
$serverReady = $false

for ($attempt = 0; $attempt -lt 30; $attempt++) {
    if ($appProcess.HasExited) {
        break
    }

    try {
        $response = Invoke-WebRequest -Uri "http://127.0.0.1:8001/" -UseBasicParsing -TimeoutSec 2
        if ($response.StatusCode -eq 200) {
            $serverReady = $true
            break
        }
    } catch {
        Start-Sleep -Seconds 1
    }
}

if (-not $serverReady) {
    Write-Host "The kiosk server did not start on port 8001."
    Read-Host "Press Enter to close"
    exit 1
}

Write-Host ""
Write-Host "Kiosk is running."
Write-Host "Admin: $adminUrl"
Write-Host "Customer: http://127.0.0.1:8001/"
Start-Process $adminUrl
