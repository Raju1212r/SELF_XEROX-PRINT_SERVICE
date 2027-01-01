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

$cloudflared = Get-Command cloudflared -ErrorAction SilentlyContinue
if ($cloudflared) {
    $cloudflaredPath = $cloudflared.Source
} else {
    $cloudflaredPath = "C:\Program Files (x86)\cloudflared\cloudflared.exe"
}
if (-not (Test-Path $cloudflaredPath)) {
    Write-Host "cloudflared is not installed. Install it with: winget install --id Cloudflare.cloudflared" -ForegroundColor Red
    exit 1
}

Write-Host "Starting temporary Cloudflare Tunnel for http://127.0.0.1:8001/" -ForegroundColor Green
Write-Host "Copy the generated trycloudflare.com URL into Admin > Change settings > Fixed kiosk address." -ForegroundColor Yellow
& $cloudflaredPath tunnel --url http://127.0.0.1:8001
