# QR Code-Based Secure Key Exchange for Encrypted File Sharing Using AES over Blowfish with Biometric Eye-Scan Authentication

An enterprise-style, multi-factor zero-trust cryptographic file exchange web application built with Flask, SQLAlchemy, cryptography/PyCryptodome, and OpenCV/MediaPipe biometrics.

1. **Password-Derived Key Wrapping (PBKDF2-HMAC-SHA256 + AES-256-GCM)** prevents raw cryptographic key leakage in QR codes.
2. **Dual Symmetric Ciphers (AES-128-CBC & Blowfish-CBC)** with PKCS7 padding and Encrypt-then-MAC **HMAC-SHA256** integrity verification.
3. **Biometric Periocular/Eye-Scan Module** powered by facial/eye landmark localization, CLAHE normalization, spatial LBP histograms, and concentric annular ring statistics.
4. **Active Blink Liveness Verification** using Eye Aspect Ratio (EAR) drop and recovery to thwart static photograph replays.
5. **Server-Enforced 6-Step Receiver State Machine** strictly blocking out-of-order requests with HTTP 403.
6. **Rate Limiting & Lockout Engine** (5 password failures or 3 eye mismatches lock the transfer for 15 minutes).
7. **Immutable Sanitized Audit Logging** tracking all security events with zero secrets recorded.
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
- `SECRET_KEY`: Flask session signing secret (automatically generates a random 32-byte key per runtime if omitted).
- `PORT`: Server listening port (defaults to `5000`).
- `FLASK_DEBUG`: Set to `1` only for local debugging (defaults to `0`).
- `SESSION_COOKIE_SECURE`: Set to `1` when serving behind HTTPS.
- `BIOMETRIC_SECRET_KEY`: Secret used to derive the AES-256-GCM key that encrypts stored biometric templates at rest.

---

## 2. Theme Toggle (Light / Dark / System)

The navigation bar includes an accessible three-state theme switcher (**Light**, **Dark**, **System**):
- **First Visit:** Automatically follows your operating system color preference via `prefers-color-scheme`.
- **Manual Override:** Selecting **Light**, **Dark**, or **System** updates all CSS design tokens immediately (`data-theme` on `<html>`), updates native controls (`color-scheme`), and re-themes the Chart.js graphs on `/comparison` live.
- **Persistence & No Flash:** Your choice is stored in `localStorage` (`crypto-cp-theme`, wrapped safely in `try/catch`) and applied by an inline `<head>` script before the first paint so there is no flash of the wrong theme.
- **Reduced Motion:** Theme transitions are disabled automatically when `prefers-reduced-motion: reduce` is active.

---

## 3. Strict 6-Step Receiver State Machine

All receiver endpoints validate progression via `ReceiverStateMachine`:

$$\text{INITIAL} \longrightarrow \text{QR\_OK} \longrightarrow \text{PASSWORD\_OK} \longrightarrow \text{KEY\_SHOWN} \longrightarrow \text{EYE\_ENROLLED} \longrightarrow \text{EYE\_VERIFIED} \longrightarrow \text{DATA\_VIEW}$$

| Step | State | Action & Security Enforcement | Out-of-Order Behavior |
| :--- | :--- | :--- | :--- |
| **1. QR Scan** | `QR_OK` | Scans/uploads QR image or pastes wrapped token. Verifies transfer ID & token integrity. | Re-initializes session |
| **2. Password** | `PASSWORD_OK` | Unwraps AES/Blowfish key via PBKDF2 + AES-256-GCM. 5 failures lock transfer for 15 min. | HTTP 403 Forbidden |
| **3. Secret Key** | `KEY_SHOWN` | Displays masked key & IV in monospace with explicit Reveal button and 30s auto-hide countdown. | HTTP 403 Forbidden |
| **4. Eye Enroll** | `EYE_ENROLLED` | Captures 15–20 quality webcam frames (rejects dark/blurry/no-face frames) and encrypts template at rest. | HTTP 403 Forbidden |
| **5. Eye Verify** | `EYE_VERIFIED` | Requires active blink (EAR drop & recovery) + cosine similarity $\ge 0.90$. 3 failures lock for 15 min. | HTTP 403 Forbidden |
| **6. View Data** | `DATA_VIEW` | Verifies HMAC-SHA256, decrypts in memory, renders data table, and serves decrypted `.xlsx` download. | HTTP 403 Forbidden |

---

## 4. End-to-End Demo Script

### Part A: Sender Portal (`http://127.0.0.1:5000/sender`)
1. Click **"Load Sample Contract (.xlsx)"** (loads `data/sample_contract.xlsx` and pre-fills `CapstoneSecret#2026`), or drag-and-drop any `.xlsx` workbook.
2. Select **AES-128-CBC** (or **Blowfish-CBC** to compare).
3. Review the password strength meter (or enter your own passphrase, min 6 chars) and toggle visibility if desired.
4. Click **"Encrypt File & Generate Wrapped QR"**.
5. Review the resulting Transfer ID, CSV size, encryption time (ms), throughput (KB/s), and generated QR code. Download the QR PNG or `.enc` file, then click **"Proceed to Receiver Flow"**.

### Part B: Receiver Portal (`http://127.0.0.1:5000/receiver`)
1. **Step 1 (QR Scan):** Click **"Submit Token"** (auto-populated from your sender session), upload the saved QR PNG, or scan via webcam.
2. **Step 2 (Password):** Enter `CapstoneSecret#2026` and click **"Verify & Unwrap Key"**.
3. **Step 3 (Secret Key):** Observe the masked monospace key/IV. Click **"Reveal Key"** to inspect the hex values and watch the 30-second auto-hide countdown, then click **"Proceed to Step 4: Eye Scan Enrollment"**.
4. **Step 4 (Eye Enroll):** Grant webcam access and click **"Start Eye Scan Capture"**. Keep your eyes centered in the guides until 20 quality frames are captured and encrypted.
5. **Step 5 (Eye Verify):** Click **"Start Live Eye Verification"**, look at the webcam, and **blink naturally** when prompted. Once liveness and cosine similarity ($\ge 90\%$) pass, the flow advances automatically.
6. **Step 6 (View Data):** Inspect the decrypted spreadsheet in the scrollable table and click **"Download Decrypted Excel (.xlsx)"**.

### Part C: Performance Comparison & Audit Logs
- Visit **`/comparison`** and click **"Run Benchmark"** to measure real-time AES-128-CBC vs Blowfish-CBC latency and throughput across 10 KB–1,000 KB payloads, and toggle Light/Dark mode to watch the Chart.js graphs update live.
- Visit **`/admin/audit-logs`** to search and filter sanitized security events (`SUCCESS`, `FAILURE`, `LOCKED`, `403 BLOCKED`).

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
| `FLASK_ENV` | Recommended | `production` |
| `FLASK_DEBUG` | Recommended | `0` |
| `SESSION_COOKIE_SECURE` | Recommended | `1` (defaults to `1` in production; both Vercel and Render serve HTTPS) |
| `DATA_DIR` | Optional (Persistence) | Path to mounted Render Persistent Disk (e.g., `/var/data`) for `crypto_cp.db`, `encrypted/`, and `qrcodes/` (defaults to `./data`). |
| `DATABASE_URL` | Optional | SQLAlchemy connection string (defaults to `sqlite:///<DATA_DIR>/crypto_cp.db`). |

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
