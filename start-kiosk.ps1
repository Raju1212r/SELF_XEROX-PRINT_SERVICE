$ErrorActionPreference = "Stop"

Set-Location $PSScriptRoot
$env:KIOSK_PORT = "8001"

$python = $null
$pythonArgsPrefix = @()

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

if (Test-Path $venvPython) {
    $python = $venvPython
    $pythonArgsPrefix = @()
} else {
    foreach ($candidate in @(
        @{ Command = "py"; Args = @("-3.13") },
        @{ Command = "py"; Args = @("-3") },
        @{ Command = "python"; Args = @() }
    )) {
        if (Get-Command $candidate.Command -ErrorAction SilentlyContinue) {
            $basePython = $candidate.Command
            $basePythonArgs = $candidate.Args

            try {
                & $basePython @basePythonArgs "-m" "venv" ".venv"
                if ($LASTEXITCODE -eq 0 -and (Test-Path $venvPython)) {
                    $python = $venvPython
                    $pythonArgsPrefix = @()
                    break
                }
            } catch {
                $python = $null
            }
        }
    }
}

if (-not $python) {
    Write-Host "Python was not found. Install Python 3.13 or newer, then run this launcher again."
    Write-Host "Suggested command: winget install --id Python.Python.3.13 -e"
    Read-Host "Press Enter to close"
    exit 1
}

Write-Host "Checking kiosk dependencies..."
& $python @pythonArgsPrefix "-m" "pip" "install" "--upgrade" "pip"
& $python @pythonArgsPrefix "-m" "pip" "install" "-r" "requirements.txt"
if ($LASTEXITCODE -ne 0) {
    Write-Host "Dependency setup failed."
    Read-Host "Press Enter to close"
    exit 1
}

try {
    $desktop = [Environment]::GetFolderPath("Desktop")
    $shortcutPath = Join-Path $desktop "Self Xerox Kiosk.lnk"
    $launcherPath = Join-Path $PSScriptRoot "start-kiosk.cmd"
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = $launcherPath
    $shortcut.WorkingDirectory = $PSScriptRoot
    $shortcut.Description = "Start the Self Xerox Print Kiosk"
    $shortcut.Save()
} catch {
    Write-Host "The desktop shortcut could not be created. The launcher still works from this folder."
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
