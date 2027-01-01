# Self-Service Print Kiosk

## Quick offline setup for Windows

An administrator does not need Visual Studio Code or a terminal.

1. Download or copy the whole project folder.
2. Install Python 3.13 from https://www.python.org/downloads/ if Python is not already installed.
3. Double-click `setup-kiosk.cmd`.

The setup will:

- Create a private `.venv` environment.
- Install the project dependencies.
- Create a `Self Xerox Kiosk` shortcut on the Desktop.
- Start the kiosk on port `8001`.
- Open the offline admin page.

After setup, launch the app later by double-clicking `Self Xerox Kiosk` on the Desktop or
double-clicking `start-kiosk.cmd`.

Offline admin link:

```text
http://127.0.0.1:8001/admin
```

Offline customer link:

```text
http://127.0.0.1:8001/
```

Keep the Python server window open while the kiosk is in use. The default admin password is `12345`.

## Start in test mode

Test mode is enabled by default. It writes a copy of each accepted document into:

- `dry_run/Printer 1/`
- `dry_run/Printer 2/`

It never sends a real print job.

```powershell
py -3.13 -m pip install -r requirements.txt
py -3.13 app.py
```

Open `http://127.0.0.1:8000/` locally. If port 8000 is already in use:

```powershell
$env:KIOSK_PORT="8001"
py -3.13 app.py
```

## Internet access for users

For customers using mobile internet instead of the kiosk Wi-Fi, start both the
Flask server and public tunnel:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\start-public-kiosk.ps1
```

Localtunnel prints a temporary public HTTPS URL such as:
`https://<temporary-tunnel-address>`

Set that URL as the **Fixed kiosk address** in the admin panel and print the
poster. Keep the laptop and both terminal windows running.

Quick Tunnel URLs are temporary and change whenever the tunnel restarts. For a
permanent QR address, create a Cloudflare account, add a named tunnel and a
domain, then replace the tunnel start command with that named tunnel.

Then open `http://127.0.0.1:8001/` locally.

The default admin password is `12345`. Change it from the admin settings page with
**New admin password**.

To choose a different password before first startup, set:

```powershell
$env:ADMIN_PASSWORD="12345"
$env:FLASK_SECRET_KEY="choose-a-long-random-secret"
py -3.13 app.py
```

Admin: `http://127.0.0.1:8001/admin`

## Windows and SumatraPDF

Install physical printers in Windows and copy the exact printer names shown in
**Settings**. Install SumatraPDF, set its executable path in the admin panel, then
configure Printer 1 and Printer 2. Leave Test mode checked until you are ready.

Do not enable real printing until you approve it. To print a real page, turn off
Test mode only after approval and use a paid test job.

## Fixed QR and Wi-Fi address

Set **Fixed kiosk address** in the admin panel to the laptop's static address, for
example `http://<laptop-ip>:8001` or a public HTTPS tunnel address. The saved address is persistent. Open
`/print` for a printable poster. The QR contains that saved address.

Reserve the laptop IP in the router/DHCP reservation settings:

1. Find the laptop Wi-Fi IPv4 address with `ipconfig`.
2. Find the laptop's Wi-Fi MAC address in adapter details.
3. In the router admin page, create a DHCP reservation using that MAC and IPv4 address.
4. Keep Wi-Fi and power adapters active. Optionally set the Windows network profile to Private.

## macOS/Linux

Install dependencies and run `python3 app.py`. Printing uses `lp` and requires
printer names to exist in `lpstat -a`.

## Automatic cleanup

The cleanup worker checks unpaid and paid-but-unconfirmed expirations every
minute. It runs the full sweep every 12 hours, removing completed uploads and
marking paid-but-unconfirmed uploads older than 24 hours for refund.

## Customer name and multiple files

Customers must enter their name before uploading. They may select multiple PDF,
JPG or PNG files in one job. Each file is limited to 20 MB. Pages are counted
from all uploaded documents and used for the single exact UPI amount.

## Real printing and soft-copy fallback

Real mode is enabled. If the selected physical printer is unavailable or
SumatraPDF is not installed, the job is saved as a soft copy in
`dry_run/Printer 1` or `dry_run/Printer 2` instead of being marked failed.

## One-at-a-time UPI step

When a customer confirms print options and reaches the UPI payment step, the
server holds a payment lock for that job. Other customers see a wait page and
cannot upload another file until the current job is confirmed or rejected, or
its 10-minute unpaid window expires.

The payment lock refreshes while the UPI page is open and automatically expires
after 5 minutes if the customer's internet is lost before payment. Tapping
"I have paid" releases the lock immediately so the next customer can proceed.

## Free manual payment confirmation

This setup uses a constant QR uploaded in admin settings and has no
payment-gateway fees. The customer only taps **I have paid**.
The admin verifies the incoming UPI transaction in the UPI app and enters:

- Required amount (shown for comparison)
- Amount paid
- Payer name
- Payment date and time
- UTR/reference number, if available

The admin presses Confirm or Reject/refund in the live dashboard. Customers
do not enter or choose any payment details.

Confirmation is blocked unless the verified amount exactly matches the required
amount, payer name and payment time are entered, and an optional UTR has not
already been used by another job.

## Admin settings behavior

The settings panel is collapsed by default and opens only when the admin
selects **Change settings**. Live job updates refresh counters, payment-lock
status and job cards without refreshing or closing the settings panel.
Saving settings performs one normal redirect and collapses the panel.

## Paper bundle alerts

The admin can set remaining paper bundles for Printer 1 and Printer 2.
When a printer reaches 0 bundles, the live admin dashboard displays an orange
warning: "Paper bundles finished." After replenishing paper, set the bundle
count back to a positive value in Change settings.

## Tests

```powershell
py -3.13 -m pytest -q
```

## Fast uploads

Customer files are streamed directly to temporary storage instead of being held
fully in server memory. The upload page shows selected file count and transfer
progress. Up to 10 files can be submitted in one job, with 20 MB allowed per file.

## Delete job data

Each live admin job card includes a **Delete data** button. After confirmation,
it removes the job record, uploaded private documents, job-document records,
and matching Printer 1/Printer 2 soft-copy files. This action is immediate and
does not wait for the 12-hour cleanup cycle.
