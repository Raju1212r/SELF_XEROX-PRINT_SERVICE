$env:KIOSK_PORT = "8001"

Start-Process -FilePath "python" -ArgumentList "app.py" -WorkingDirectory $PSScriptRoot
Start-Sleep -Seconds 3

npx --yes localtunnel --port 8001
