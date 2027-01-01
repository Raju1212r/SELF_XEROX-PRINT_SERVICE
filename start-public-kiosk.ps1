$env:KIOSK_PORT = "8001"

$python = Get-Command py -ErrorAction SilentlyContinue
if ($python) {
    Start-Process -FilePath "py" -ArgumentList "-3.13", "app.py" -WorkingDirectory $PSScriptRoot
} else {
    Start-Process -FilePath "python" -ArgumentList "app.py" -WorkingDirectory $PSScriptRoot
}

for ($attempt = 1; $attempt -le 20; $attempt++) {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:8001/" -TimeoutSec 2
        if ($response.StatusCode -eq 200) {
            break
        }
    } catch {}
    Start-Sleep -Seconds 1
}

$nodeDirectory = "C:\Program Files\nodejs"
if (Test-Path $nodeDirectory) {
    $env:Path = "$nodeDirectory;$env:Path"
}

$npx = Get-Command npx -ErrorAction SilentlyContinue
if (-not $npx) {
    Write-Host "Node.js/npx is not available. Install Node.js LTS, then run this script again." -ForegroundColor Red
    exit 1
}

Write-Host "Starting public tunnel for http://127.0.0.1:8001/" -ForegroundColor Green
& $npx.Source --yes localtunnel --port 8001
