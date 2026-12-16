# Printer QR Scanner
QR-based order system for print/xerox shops (Flask + SQLite).

## Run Locally
```bash
pip install -r requirements.txt
python app.py
```
Production local server on Windows:
```bash
python wsgi.py
```
Open http://127.0.0.1:5000/register

Forgot password:
- In web UI: click **Forgot password?** on `/login` (OTP reset)
- Or CLI on main PC: `python reset_password.py`

## Features
- **Multi-shop QR ordering**: Shop dashboard, custom rates, open/close timings, daily 4-digit counter code, sound alerts, passport 8-up photo sheet generator.
- **DOCX support**: Customers can upload `.docx` documents alongside `.pdf`, `.jpg`, `.png`. Converts via LibreOffice (if installed) or pure-Python `python-docx` + `reportlab`, supporting page counts and page ranges (`1-3,5`).
- **Direct printing**: Detect local PC printers in Settings (`Detect PC Printers`) and print approved orders directly from the dashboard (`Direct Print`) via Windows print handlers / SumatraPDF / CUPS `lp`.
- **OTP verification**: Web UI forgot-password OTP reset + optional per-shop customer mobile OTP verification (`SMTP`, `Twilio`, custom `OTP_WEBHOOK_URL`, or dev-mode fallback).
- **Payment auto-verify**:
  - **Razorpay**: Per-shop or env-var Razorpay Checkout + `/webhooks/razorpay` HMAC-SHA256 verification.
  - **UPI UTR & SMS Webhook**: Customers can submit their UPI UTR/Ref on the order page, and an SMS-forwarder app can POST incoming credit SMS/amount/UTR to `/api/payment-webhook` with `X-Webhook-Secret` to auto-mark orders paid.
- **Online hosting**: Ready for Render (`render.yaml`), Heroku/Railway (`Procfile`), or Docker (`Dockerfile`), with `/healthz`, `ProxyFix`, `.env` support, and `wsgi.py`.

## Files
- `app.py`: Flask app, routes, pricing, SQLite schema/migrations
- `docx_utils.py`: `.docx` validation and PDF conversion
- `print_utils.py`: OS printer discovery and direct printing
- `otp_utils.py`: OTP generation, delivery, and verification
- `payment_utils.py`: Razorpay and UPI SMS/UTR auto-verification helpers
- `wsgi.py`: Production WSGI entry point
- `templates/`: HTML templates
