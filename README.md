# QR Code-Based Secure Key Exchange for Encrypted File Sharing Using AES over Blowfish with Biometric Eye-Scan Authentication

An enterprise-style, multi-factor zero-trust cryptographic file exchange web application built with Flask, SQLAlchemy, cryptography/PyCryptodome, and OpenCV/MediaPipe biometrics.

1. **Strict Role-Based Access Control (Sender vs. Receiver)** ensures senders can never decrypt or view transferred files, and receivers can only open transfers addressed to their account.
2. **One-Time Receiver Eye Enrollment (`My Eye Profile`)** captures 20 quality frames + blink liveness once per receiver account, encrypts the template at rest (AES-256-GCM), and requires password + existing eye verification to change or delete.
3. **Any-File Authenticated Encryption (AES-128-CBC & Blowfish-CBC + HMAC-SHA256)** encrypts raw bytes of any file type (PDF, PNG, DOCX, ZIP, TXT, CSV, XLSX, etc.) alongside authenticated filename, MIME, and size metadata.
4. **Password-Derived Recipient-Bound Key Wrapping (PBKDF2-HMAC-SHA256 + AES-256-GCM)** seals keys, IVs, and recipient identity inside the QR envelope.
5. **Server-Enforced 5-Step Receiver Flow (`LOGGED_IN -> TRANSFER_SELECTED -> PASSWORD_OK -> KEY_SHOWN -> EYE_VERIFIED -> DATA_VIEW`)** with 15-minute lockouts on 5 wrong passwords or 3 wrong eye scans.
6. **Safe Browser Previews & Download-Only Protections** allow safe inline previews for images, PDF, text/CSV/JSON, and XLSX tables while forcing HTML/SVG/archives to download-only (`X-Content-Type-Options: nosniff`, `Content-Disposition: attachment`).
7. **Immutable Sanitized Audit Logging & CSRF Protection** tracking security events with `ProxyFix` real client IP resolution and zero secrets recorded.
8. **Accessible Light, Dark & System Themes** with WCAG AA+ contrast, inline SVG iconography, and theme-aware Chart.js visualizations.

> **Webcam Biometric Scope:** Standard RGB webcams provide **periocular / eye-region recognition** under ambient visible-spectrum illumination. Medical-grade or forensic iris recognition (e.g., ISO/IEC 19794-6) requires dedicated Near-Infrared (NIR 700–900 nm) illumination and high-magnification IR optics.

---

## 1. How to Run Locally

### Prerequisites
- Python 3.10+ (verified on Python 3.13)
- Modern web browser (Chrome, Edge, Firefox, or Safari) with webcam access (or QR image upload fallback)

### Fresh Environment Setup
```bash
# 1. Create and activate a virtual environment
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Run the complete automated test suite
python run_all_tests.py

# 4. Start the Flask application
python app.py
```

The application will be available at **`http://127.0.0.1:5000`**.

### Optional Environment Variables
- `SECRET_KEY`: Flask session & CSRF signing secret (required in production; auto-generated locally if omitted).
- `BIOMETRIC_SECRET_KEY`: Secret used to derive the AES-256-GCM key for stored biometric templates (required in production).
- `DATABASE_URL`: SQLAlchemy database URL (PostgreSQL recommended on Render via `psycopg2-binary`; falls back to SQLite at `<DATA_DIR>/crypto_cp.db` if omitted).
- `MAX_UPLOAD_MB`: Maximum upload size per file in MB (defaults to `25`).
- `DEMO_MODE`: Set to `1` to seed one demo `sender` and one demo `receiver` when the `users` table is empty (reads `DEMO_SENDER_PASSWORD` and `DEMO_RECEIVER_PASSWORD` from env vars; never uses hard-coded passwords).
- `PORT`: Server listening port (defaults to `5000`).
- `FLASK_DEBUG`: Set to `1` only for local debugging (defaults to `0`).
- `SESSION_COOKIE_SECURE`: Set to `1` when serving behind HTTPS (defaults to `1` in production).

---

## 2. Theme Toggle (Light / Dark / System)

The navigation bar includes an accessible three-state theme switcher (**Light**, **Dark**, **System**):
- **First Visit:** Automatically follows your operating system color preference via `prefers-color-scheme`.
- **Manual Override:** Selecting **Light**, **Dark**, or **System** updates all CSS design tokens immediately (`data-theme` on `<html>`), updates native controls (`color-scheme`), and re-themes the Chart.js graphs on `/comparison` live.
- **Persistence & No Flash:** Your choice is stored in `localStorage` (`crypto-cp-theme`, wrapped safely in `try/catch`) and applied by an inline `<head>` script before the first paint so there is no flash of the wrong theme.
- **Reduced Motion:** Theme transitions are disabled automatically when `prefers-reduced-motion: reduce` is active.

---

## 3. Roles, Registration & Strict Authentication Flow

### Accounts & Role Separation
- Visit **`/register`** to create an account with role **`sender`** or **`receiver`** (or enable `DEMO_MODE=1` with `DEMO_SENDER_PASSWORD` and `DEMO_RECEIVER_PASSWORD` env vars to auto-seed `demo_sender` and `demo_receiver` on empty startup).
- **Sender (`sender`):** Sees **Send File** (`/sender`) and **Sent Files** (`/sender/sent`). Cannot open `/receiver*` or decrypt any transfer (HTTP 403).
- **Receiver (`receiver`):** Sees **Inbox** (`/receiver/inbox`) and **My Eye Profile** (`/receiver/enroll`). Cannot upload/send files (HTTP 403).
- **Receiver One-Time Eye Enrollment (`/receiver/enroll`):** Required once after registration before any file can be opened. Captures 20 quality frames + blink liveness check. Re-enrolling or deleting an existing template requires **both** the receiver's login password and live verification against the current template.

### Open-File State Machine (`ReceiverStateMachine`)
For every incoming transfer, `transfer.recipient_id == session user` is verified on every request:

$$\text{LOGGED\_IN} \longrightarrow \text{TRANSFER\_SELECTED} \longrightarrow \text{PASSWORD\_OK} \longrightarrow \text{KEY\_SHOWN} \longrightarrow \text{EYE\_VERIFIED} \longrightarrow \text{DATA\_VIEW}$$

| Step | State | Action & Security Enforcement | Out-of-Order / Wrong User |
| :--- | :--- | :--- | :--- |
| **1. Inbox / QR** | `TRANSFER_SELECTED` | Selects transfer from Inbox or scans recipient-bound QR token. | HTTP 403 Forbidden |
| **2. Password** | `PASSWORD_OK` | Unwraps key/IV via PBKDF2 + AES-256-GCM. 5 failures lock transfer 15 min. | HTTP 403 / 423 |
| **3. Secret Key** | `KEY_SHOWN` | Displays masked key & IV with Reveal toggle and 30s auto-hide countdown. | HTTP 403 Forbidden |
| **4. Eye Verify** | `EYE_VERIFIED` | Live webcam blink liveness + cosine similarity $\ge 0.90$ vs enrolled template. 3 failures lock 15 min. | HTTP 403 / 423 |
| **5. View & Download** | `DATA_VIEW` | Verifies HMAC-SHA256, decrypts in memory, renders safe preview (image/PDF/text/XLSX table; HTML & SVG strictly download-only), serves attachment download. | HTTP 403 Forbidden |

---

## 4. End-to-End Walkthrough

1. **Receiver Registers & Enrolls Once:** Register a `receiver` account at `/register` -> complete 20-frame + blink eye enrollment at `/receiver/enroll`.
2. **Sender Encrypts & Sends Any File:** Register/log in as `sender` -> open `/sender` -> search and select the eye-enrolled receiver -> choose any file (PDF, PNG, DOCX, ZIP, TXT, CSV, XLSX, etc., up to `MAX_UPLOAD_MB`) -> pick AES-128-CBC or Blowfish-CBC -> enter transfer passphrase -> click **Encrypt File & Send to Receiver**. Track status (`Sent` -> `Opened by receiver at ...` / `Locked`) on `/sender/sent`.
3. **Receiver Authenticates & Decrypts:** Log in as the recipient `receiver` -> open `/receiver/inbox` -> click **Authenticate & Open** -> confirm selection or scan QR -> enter transfer passphrase -> inspect ephemeral key -> pass live blink + eye verification -> preview safely and click **Download File**.
4. **Comparison & Audit Trail:** Logged-in users can benchmark AES-128-CBC vs Blowfish-CBC at `/comparison` and review their scoped sanitized events at `/admin/audit-logs`.

---

## 5. Automated Testing

Run the full suite (cryptography, state machine, biometrics, security, routes, and error pages):

```bash
python run_all_tests.py
```

---

## 6. Deploy (Render Backend + Vercel Front-Door Proxy)

Because this full-stack Python Flask application bundles MediaPipe + OpenCV (>250 MB serverless bundle limit) and relies on stateful biometric buffers + SQLite storage, **Render** hosts the real Flask/Gunicorn backend (`https://crypo-capstone.onrender.com`) while **Vercel** (`frontend/vercel.json`) acts as a clean zero-build single-origin HTTPS reverse proxy.

### A. Render Dashboard Settings (Backend)
- **Root Directory:** *(leave blank — repo root contains `app.py` and `requirements.txt`)*
- **Runtime / Python Version:** `Python 3` (`.python-version` pins `3.11.9`)
- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `gunicorn app:app --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:$PORT`
- **Health Check Path:** `/healthz`

> **Important if upgrading an older Render service:** Clear any stale **Root Directory** (such as `backend`) and verify **Start Command** points to `app:app` rather than `wsgi:app`.

### B. Vercel Dashboard Settings (Front-Door Proxy: `secure-key-xchange`)
- **Root Directory:** `frontend`
- **Framework Preset:** `Other`
- **Build Command:** *(empty, Override OFF — clear any old `vite build` command)*
- **Output Directory:** `public` (or leave default from `frontend/vercel.json`, which points to empty `frontend/public/` with no `index.html`)
- **Install Command:** *(empty, Override OFF — no `npm install` needed)*

`frontend/vercel.json` rewrites `/` and `/(.*)` directly to `https://crypo-capstone.onrender.com/$1`, giving browsers a single HTTPS origin (required for webcam `getUserMedia` and session cookies without CORS). The Flask app wraps `ProxyFix` so `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host` propagate client IPs accurately into `AuditLog`.

### Environment Variables (Render Dashboard -> Environment)
| Variable | Required | Value / Notes |
| :--- | :--- | :--- |
| `SECRET_KEY` | Yes | Random 32+ char hex secret (sessions & CSRF signing). App refuses to boot in production without it. |
| `BIOMETRIC_SECRET_KEY` | Yes | Random 32+ char hex secret (AES-256-GCM biometric template key derivation). App refuses to boot in production without it. |
| `DATABASE_URL` | Recommended | Managed PostgreSQL URL (survives restarts via `psycopg2-binary`). Falls back to SQLite when omitted. |
| `MAX_UPLOAD_MB` | Optional | Maximum file upload size in MB (default `25`). |
| `DEMO_MODE` | Optional | Set to `1` alongside `DEMO_SENDER_PASSWORD` and `DEMO_RECEIVER_PASSWORD` to seed demo accounts when the DB is empty. |
| `FLASK_ENV` | Recommended | `production` |
| `FLASK_DEBUG` | Recommended | `0` |
| `SESSION_COOKIE_SECURE` | Recommended | `1` (defaults to `1` in production; both Vercel and Render serve HTTPS) |
| `DATA_DIR` | Optional (Persistence) | Path to mounted Render Persistent Disk (e.g., `/var/data`) for encrypted `.enc` and QR files (defaults to `./data`). |

### Reading Logs & Optional Keep-Alive
- **Render Build Logs:** Open Render Dashboard -> service -> **Logs** -> filter **Build**. If `mediapipe` pulls non-headless `opencv-contrib-python` and triggers `ImportError: libGL.so.1` on minimal Linux, set **Build Command** to:
  `pip install -r requirements.txt && pip uninstall -y opencv-contrib-python opencv-python && pip install --no-cache-dir opencv-python-headless==4.11.0.86`
- **Render Runtime Logs:** Filter **Runtime** in Render Logs to confirm `GET /healthz 200` and ensure no OOM `SIGKILL` (keep `--workers 1 --threads 4`).
- **Vercel Logs:** Open Vercel Dashboard -> `secure-key-xchange` -> **Deployments** -> **Build Logs** (confirm no `npm install` or `vite build` runs).
- **Optional Keep-Alive Cron:** `.github/workflows/keepalive.yml` pings `/healthz` every 10 minutes via GitHub Actions (`workflow_dispatch` or scheduled cron) to reduce free-tier cold starts. Disable it under GitHub **Actions** if not needed.

### Render Free Tier Limits
- **HTTPS Ready:** Both Vercel and Render provide TLS/HTTPS automatically for webcam `getUserMedia` access.
- **15-Minute Spin-Down & Slow First Request:** Free web services sleep after 15 minutes of inactivity; the first request after sleep can take ~50s (and may briefly trigger a retryable `504` wake-up prompt on the Vercel proxy).
- **Ephemeral Filesystem on Free Plan:** Render's Free tier wipes its disk on restart/redeploy, erasing transfers, encrypted `.enc`/QR files, enrolled biometric templates, and audit logs unless you attach a **Render Persistent Disk** (paid `starter` plan, mounted at `/var/data` with `DATA_DIR=/var/data`) or managed PostgreSQL (`DATABASE_URL`).

---

## 7. Screenshots

Light and dark theme screenshots across desktop (`1280px`) and mobile (`375px`) viewports are saved in `docs/screenshots/`.
