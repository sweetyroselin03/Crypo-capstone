document.addEventListener('DOMContentLoaded', () => {
    let currentStep = 1;
    let activeStream = null;
    let enrollInterval = null;
    let verifyInterval = null;
    let countdownInterval = null;
    let lockoutTimerInterval = null;
    let secretKeyData = null;
    let isKeyMasked = true;

    const ICONS = {
        check: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>',
        alert: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
        info: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>',
        eye: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>',
        eyeOff: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>',
        copy: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
        spinner: '<svg class="icon icon-sm icon-spin" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>',
        camera: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/></svg>',
        lock: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>'
    };

    const alertBanner = document.getElementById('alertBanner');
    const lockoutPanel = document.getElementById('lockoutPanel');
    const lockoutMessage = document.getElementById('lockoutMessage');
    const lockoutTimerText = document.getElementById('lockoutTimerText');
    const stepPanelsContainer = document.getElementById('stepPanelsContainer');

    const stepIndicators = {
        1: document.getElementById('stepIndicator1'),
        2: document.getElementById('stepIndicator2'),
        3: document.getElementById('stepIndicator3'),
        4: document.getElementById('stepIndicator4'),
        5: document.getElementById('stepIndicator5'),
        6: document.getElementById('stepIndicator6')
    };

    const stepPanels = {
        1: document.getElementById('panelStep1'),
        2: document.getElementById('panelStep2'),
        3: document.getElementById('panelStep3'),
        4: document.getElementById('panelStep4'),
        5: document.getElementById('panelStep5'),
        6: document.getElementById('panelStep6')
    };

    function escapeHtml(value) {
        const div = document.createElement('div');
        div.textContent = value === undefined || value === null ? '' : String(value);
        return div.innerHTML;
    }

    function showAlert(message, type = 'danger') {
        const icon = type === 'success' ? ICONS.check : (type === 'info' ? ICONS.info : ICONS.alert);
        alertBanner.className = `alert-box alert-${type}`;
        alertBanner.innerHTML = `${icon}<span>${escapeHtml(message)}</span>`;
        alertBanner.style.display = 'flex';
        alertBanner.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }

    function hideAlert() {
        alertBanner.style.display = 'none';
    }

    function showLockoutScreen(message) {
        stopCamera();
        if (countdownInterval) clearInterval(countdownInterval);
        if (stepPanelsContainer) stepPanelsContainer.style.display = 'none';
        if (lockoutPanel) lockoutPanel.style.display = 'flex';
        if (lockoutMessage) lockoutMessage.textContent = message;

        let secondsLeft = 15 * 60;
        const match = /(\d+)\s*min/.exec(message);
        if (match) secondsLeft = parseInt(match[1], 10) * 60;

        if (lockoutTimerInterval) clearInterval(lockoutTimerInterval);
        const renderLockClock = () => {
            const m = Math.floor(secondsLeft / 60);
            const s = secondsLeft % 60;
            if (lockoutTimerText) {
                lockoutTimerText.textContent = `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')} remaining`;
            }
        };
        renderLockClock();
        lockoutTimerInterval = setInterval(() => {
            if (secondsLeft > 0) {
                secondsLeft--;
                renderLockClock();
            } else {
                clearInterval(lockoutTimerInterval);
            }
        }, 1000);
    }

    function setStep(stepNumber) {
        currentStep = stepNumber;
        hideAlert();

        for (let i = 1; i <= 6; i++) {
            stepPanels[i].style.display = (i === stepNumber) ? 'block' : 'none';
            const indicator = stepIndicators[i];
            const circle = indicator.querySelector('.step-circle');
            const tag = indicator.querySelector('.step-state-tag');
            indicator.classList.remove('active', 'completed');
            indicator.removeAttribute('aria-current');

            if (i < stepNumber) {
                indicator.classList.add('completed');
                indicator.removeAttribute('aria-disabled');
                if (circle) circle.innerHTML = ICONS.check;
                if (tag) tag.textContent = 'Done';
            } else if (i === stepNumber) {
                indicator.classList.add('active');
                indicator.removeAttribute('aria-disabled');
                indicator.setAttribute('aria-current', 'step');
                if (tag) tag.textContent = 'Active';
            } else {
                indicator.setAttribute('aria-disabled', 'true');
                if (tag) tag.textContent = 'Locked';
            }
        }
        window.scrollTo({ top: 0, behavior: 'smooth' });
    }

    async function stopCamera() {
        if (activeStream) {
            activeStream.getTracks().forEach(track => track.stop());
            activeStream = null;
        }
        if (enrollInterval) clearInterval(enrollInterval);
        if (verifyInterval) clearInterval(verifyInterval);
    }

    async function startCamera(videoElement) {
        await stopCamera();
        try {
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                throw new Error('Browser camera API unavailable (use image upload or HTTPS)');
            }
            const stream = await navigator.mediaDevices.getUserMedia({
                video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' }
            });
            videoElement.srcObject = stream;
            activeStream = stream;
            return true;
        } catch (err) {
            showAlert(`Camera unavailable: ${err.message}. Use QR upload or token fallback where supported.`, 'danger');
            return false;
        }
    }

    function captureVideoFrameBase64(videoElement, canvasElement) {
        if (!videoElement.videoWidth) return null;
        canvasElement.width = videoElement.videoWidth;
        canvasElement.height = videoElement.videoHeight;
        const ctx = canvasElement.getContext('2d');
        ctx.drawImage(videoElement, 0, 0, canvasElement.width, canvasElement.height);
        return canvasElement.toDataURL('image/jpeg', 0.85);
    }

    // ==========================================
    // STEP 1: QR Scan
    // ==========================================
    const qrVideo = document.getElementById('qrVideo');
    const qrCanvas = document.getElementById('qrCanvas');
    const startQrCameraBtn = document.getElementById('startQrCameraBtn');
    const stopQrCameraBtn = document.getElementById('stopQrCameraBtn');
    const qrFileInput = document.getElementById('qrFileInput');
    const qrDropText = document.getElementById('qrDropText');
    const qrRawText = document.getElementById('qrRawText');
    const submitQrTokenBtn = document.getElementById('submitQrTokenBtn');

    try {
        const cachedToken = sessionStorage.getItem('last_qr_payload');
        if (cachedToken) qrRawText.value = cachedToken;
    } catch (e) {}

    startQrCameraBtn.addEventListener('click', async () => {
        const ok = await startCamera(qrVideo);
        if (ok) {
            startQrCameraBtn.style.display = 'none';
            stopQrCameraBtn.style.display = 'inline-flex';
            scanQrStream();
        }
    });

    stopQrCameraBtn.addEventListener('click', async () => {
        await stopCamera();
        startQrCameraBtn.style.display = 'inline-flex';
        stopQrCameraBtn.style.display = 'none';
    });

    function scanQrStream() {
        if (!activeStream) return;
        const frameB64 = captureVideoFrameBase64(qrVideo, qrCanvas);
        if (frameB64) {
            fetch('/api/receiver/qr-scan', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ qr_image_b64: frameB64 })
            })
            .then(res => window.parseJsonResponse(res).then(data => ({ status: res.status, data })))
            .then(({ status, data }) => {
                if (data.success) {
                    stopCamera();
                    handleQrSuccess(data);
                } else if (status === 423) {
                    showLockoutScreen(data.error);
                } else if (activeStream) {
                    setTimeout(scanQrStream, 800);
                }
            })
            .catch(() => {
                if (activeStream) setTimeout(scanQrStream, 1000);
            });
        } else {
            setTimeout(scanQrStream, 500);
        }
    }

    qrFileInput.addEventListener('change', () => {
        if (qrFileInput.files.length > 0) {
            const file = qrFileInput.files[0];
            if (qrDropText) qrDropText.textContent = `Scanning ${file.name}...`;
            const formData = new FormData();
            formData.append('qr_image', file);

            fetch('/api/receiver/qr-scan', {
                method: 'POST',
                body: formData
            })
            .then(res => window.parseJsonResponse(res).then(data => ({ status: res.status, data })))
            .then(({ status, data }) => {
                if (data.success) {
                    handleQrSuccess(data);
                } else if (status === 423) {
                    showLockoutScreen(data.error);
                } else {
                    showAlert(`QR Scan error: ${data.error}`);
                }
            })
            .catch(err => showAlert(`QR Scan failed: ${err.message}`));
        }
    });

    submitQrTokenBtn.addEventListener('click', async () => {
        const token = qrRawText.value.trim();
        if (!token) {
            showAlert('Please paste a wrapped QR payload token.');
            return;
        }

        submitQrTokenBtn.disabled = true;
        submitQrTokenBtn.innerHTML = ICONS.spinner + '<span>Validating...</span>';

        try {
            const res = await fetch('/api/receiver/qr-scan', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ qr_payload: token })
            });
            const data = await window.parseJsonResponse(res);
            if (data.success) {
                handleQrSuccess(data);
            } else if (res.status === 423) {
                showLockoutScreen(data.error);
            } else {
                showAlert(`Invalid QR Token: ${data.error}`);
            }
        } catch (err) {
            showAlert(`Submission failed: ${err.message}`);
        } finally {
            submitQrTokenBtn.disabled = false;
            submitQrTokenBtn.innerHTML = ICONS.check + '<span>Submit Token</span>';
        }
    });

    function handleQrSuccess(data) {
        document.getElementById('step2TransferId').textContent = data.transfer_id;
        showAlert(`QR verified for Transfer ID: ${data.transfer_id} (${data.cipher}-CBC)`, 'success');
        setTimeout(() => setStep(2), 500);
    }

    // ==========================================
    // STEP 2: Password Verification
    // ==========================================
    const passwordForm = document.getElementById('passwordForm');
    const receiverPassword = document.getElementById('receiverPassword');
    const toggleRecvPwdBtn = document.getElementById('toggleRecvPwdBtn');
    const attemptsLeftLabel = document.getElementById('attemptsLeftLabel');
    const verifyPasswordBtn = document.getElementById('verifyPasswordBtn');

    toggleRecvPwdBtn.addEventListener('click', () => {
        const isHidden = receiverPassword.type === 'password';
        receiverPassword.type = isHidden ? 'text' : 'password';
        toggleRecvPwdBtn.innerHTML = isHidden ? ICONS.eyeOff : ICONS.eye;
        toggleRecvPwdBtn.setAttribute('aria-pressed', isHidden ? 'true' : 'false');
        toggleRecvPwdBtn.setAttribute('aria-label', isHidden ? 'Hide password' : 'Show password');
    });

    passwordForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        const pwd = receiverPassword.value.trim();
        if (!pwd) return;

        verifyPasswordBtn.disabled = true;
        verifyPasswordBtn.innerHTML = ICONS.spinner + '<span>Unwrapping Key...</span>';

        try {
            const response = await fetch('/api/receiver/verify-password', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ password: pwd })
            });

            const data = await window.parseJsonResponse(response);

            if (data.success) {
                showAlert('Password verified. Proceeding to secret key reveal.', 'success');
                await loadSecretKey();
            } else if (response.status === 423 || data.error.toLowerCase().includes('locked')) {
                attemptsLeftLabel.textContent = 'TRANSFER LOCKED. Try again in 15 minutes.';
                attemptsLeftLabel.className = 'attempts-indicator text-danger';
                showLockoutScreen(data.error);
            } else {
                const match = /(\d+)\s*attempt/.exec(data.error || '');
                if (match) {
                    attemptsLeftLabel.textContent = `Attempts remaining: ${match[1]}`;
                }
                showAlert(data.error || 'Password verification failed');
            }
        } catch (err) {
            showAlert(`Password verification failed: ${err.message}`);
        } finally {
            verifyPasswordBtn.disabled = false;
            verifyPasswordBtn.innerHTML = ICONS.lock + '<span>Verify &amp; Unwrap Key</span>';
        }
    });

    // ==========================================
    // STEP 3: Secret Key Reveal
    // ==========================================
    const keyVal = document.getElementById('keyVal');
    const ivVal = document.getElementById('ivVal');
    const keyCipher = document.getElementById('keyCipher');
    const revealKeyBtn = document.getElementById('revealKeyBtn');
    const copyKeyBtn = document.getElementById('copyKeyBtn');
    const countdownTimer = document.getElementById('countdownTimer');
    const countdownBar = document.getElementById('countdownBar');
    const proceedToEnrollBtn = document.getElementById('proceedToEnrollBtn');

    async function loadSecretKey() {
        try {
            const res = await fetch('/api/receiver/secret-key');
            const data = await window.parseJsonResponse(res);
            if (!data.success) {
                showAlert(`Failed to retrieve secret key: ${data.error}`);
                return;
            }

            secretKeyData = data;
            keyCipher.textContent = `${data.cipher}-CBC`;
            isKeyMasked = true;
            revealKeyBtn.disabled = false;
            updateKeyDisplay();
            setStep(3);
            startKeyCountdown(data.auto_hide_seconds || 30);
        } catch (err) {
            showAlert(`Key reveal error: ${err.message}`);
        }
    }

    function updateKeyDisplay() {
        if (!secretKeyData) return;
        if (isKeyMasked) {
            keyVal.textContent = '••••••••••••••••••••••••••••••••';
            ivVal.textContent = '••••••••••••••••••••••••••••••••';
            keyVal.classList.add('masked-code');
            ivVal.classList.add('masked-code');
            revealKeyBtn.innerHTML = ICONS.eye + '<span>Reveal Key</span>';
        } else {
            keyVal.textContent = secretKeyData.key_hex;
            ivVal.textContent = secretKeyData.iv_hex;
            keyVal.classList.remove('masked-code');
            ivVal.classList.remove('masked-code');
            revealKeyBtn.innerHTML = ICONS.eyeOff + '<span>Mask Key</span>';
        }
    }

    revealKeyBtn.addEventListener('click', () => {
        isKeyMasked = !isKeyMasked;
        updateKeyDisplay();
    });

    copyKeyBtn.addEventListener('click', async () => {
        if (!secretKeyData) return;
        try {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                await navigator.clipboard.writeText(secretKeyData.key_hex);
            } else {
                throw new Error('Clipboard API unavailable');
            }
            copyKeyBtn.innerHTML = ICONS.check + '<span>Copied</span>';
            if (window.showToast) window.showToast('Key hex copied to clipboard.', 'info');
            setTimeout(() => {
                copyKeyBtn.innerHTML = ICONS.copy + '<span>Copy Key Hex</span>';
            }, 2000);
        } catch (err) {
            showAlert('Could not copy automatically. Reveal and copy the key manually.', 'info');
        }
    });

    function startKeyCountdown(totalSeconds) {
        if (countdownInterval) clearInterval(countdownInterval);
        let remaining = totalSeconds;
        countdownTimer.textContent = remaining;
        countdownBar.style.width = '100%';

        countdownInterval = setInterval(() => {
            remaining--;
            countdownTimer.textContent = remaining;
            const pct = (remaining / totalSeconds) * 100;
            countdownBar.style.width = `${Math.max(0, pct)}%`;

            if (remaining <= 0) {
                clearInterval(countdownInterval);
                isKeyMasked = true;
                updateKeyDisplay();
                revealKeyBtn.disabled = true;
                countdownTimer.textContent = '0 (Auto-hidden)';
                showAlert('Secret key auto-hidden after 30 seconds for security compliance.', 'info');
            }
        }, 1000);
    }

    proceedToEnrollBtn.addEventListener('click', () => {
        if (countdownInterval) clearInterval(countdownInterval);
        setStep(4);
        initEnrollmentStep();
    });

    // ==========================================
    // STEP 4: Eye Scan Enrollment
    // ==========================================
    const enrollVideo = document.getElementById('enrollVideo');
    const enrollCanvas = document.getElementById('enrollCanvas');
    const enrollProgressBar = document.getElementById('enrollProgressBar');
    const enrollProgressLabel = document.getElementById('enrollProgressLabel');
    const enrollProgressRing = document.getElementById('enrollProgressRing');
    const enrollFeedback = document.getElementById('enrollFeedback');
    const sharpnessBadge = document.getElementById('sharpnessBadge');
    const lightingBadge = document.getElementById('lightingBadge');
    const startEnrollCaptureBtn = document.getElementById('startEnrollCaptureBtn');
    const reEnrollBtn = document.getElementById('reEnrollBtn');

    const RING_CIRCUMFERENCE = 163.36;

    function updateRingProgress(captured, target) {
        const pct = Math.min(100, Math.round((captured / target) * 100));
        enrollProgressBar.style.width = `${pct}%`;
        enrollProgressBar.textContent = `${pct}%`;
        enrollProgressLabel.textContent = `Captured ${captured} / ${target} quality frames`;
        if (enrollProgressRing) {
            const offset = RING_CIRCUMFERENCE - (pct / 100) * RING_CIRCUMFERENCE;
            enrollProgressRing.style.strokeDashoffset = String(offset);
        }
    }

    async function initEnrollmentStep() {
        updateRingProgress(0, 20);
        if (sharpnessBadge) {
            sharpnessBadge.className = 'badge badge-outline';
            sharpnessBadge.textContent = 'Sharpness: Ready';
        }
        if (lightingBadge) {
            lightingBadge.className = 'badge badge-outline';
            lightingBadge.textContent = 'Lighting: Ready';
        }
        await startCamera(enrollVideo);
    }

    startEnrollCaptureBtn.addEventListener('click', () => {
        startEnrollCaptureBtn.disabled = true;
        startEnrollCaptureBtn.innerHTML = ICONS.spinner + '<span>Scanning Eyes (Hold Still)...</span>';
        enrollInterval = setInterval(sendEnrollFrame, 350);
    });

    async function sendEnrollFrame() {
        const frameB64 = captureVideoFrameBase64(enrollVideo, enrollCanvas);
        if (!frameB64) return;

        try {
            const res = await fetch('/api/receiver/eye-train-frame', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ frame: frameB64 })
            });

            const data = await window.parseJsonResponse(res);

            if (data.quality_error) {
                const msg = data.message || 'Low quality frame';
                enrollFeedback.innerHTML = `${ICONS.alert}<span>${escapeHtml(msg)}</span>`;
                if (sharpnessBadge) {
                    const blurry = msg.toLowerCase().includes('blur');
                    sharpnessBadge.className = blurry ? 'badge badge-warning' : 'badge badge-success';
                    sharpnessBadge.textContent = blurry ? 'Sharpness: Too Blurry' : 'Sharpness: OK';
                }
                if (lightingBadge) {
                    const darkOrGlare = msg.toLowerCase().includes('dark') || msg.toLowerCase().includes('overexposed');
                    lightingBadge.className = darkOrGlare ? 'badge badge-warning' : 'badge badge-success';
                    lightingBadge.textContent = msg.toLowerCase().includes('dark') ? 'Lighting: Too Dark' : (msg.toLowerCase().includes('overexposed') ? 'Lighting: Glare' : 'Lighting: OK');
                }
                return;
            }

            if (data.success) {
                if (sharpnessBadge) {
                    sharpnessBadge.className = 'badge badge-success';
                    sharpnessBadge.textContent = 'Sharpness: Good';
                }
                if (lightingBadge) {
                    lightingBadge.className = 'badge badge-success';
                    lightingBadge.textContent = 'Lighting: Good';
                }

                updateRingProgress(data.captured, data.target);
                enrollFeedback.innerHTML = `${ICONS.check}<span>${escapeHtml(data.message)}</span>`;

                if (data.captured >= data.target) {
                    clearInterval(enrollInterval);
                    finalizeEnrollment();
                }
            }
        } catch (err) {
            enrollFeedback.innerHTML = `${ICONS.alert}<span>Frame upload error: ${escapeHtml(err.message)}</span>`;
        }
    }

    async function finalizeEnrollment() {
        enrollFeedback.innerHTML = `${ICONS.spinner}<span>Encrypting Biometric Template...</span>`;
        try {
            const res = await fetch('/api/receiver/eye-enroll-complete', { method: 'POST' });
            const data = await window.parseJsonResponse(res);
            if (data.success) {
                showAlert('Biometric eye template enrolled and encrypted at rest.', 'success');
                stopCamera();
                setTimeout(() => {
                    setStep(5);
                    initVerificationStep();
                }, 900);
            } else {
                showAlert(`Enrollment error: ${data.error}`);
                startEnrollCaptureBtn.disabled = false;
                startEnrollCaptureBtn.innerHTML = ICONS.camera + '<span>Start Eye Scan Capture</span>';
            }
        } catch (err) {
            showAlert(`Enrollment failed: ${err.message}`);
            startEnrollCaptureBtn.disabled = false;
            startEnrollCaptureBtn.innerHTML = ICONS.camera + '<span>Start Eye Scan Capture</span>';
        }
    }

    reEnrollBtn.addEventListener('click', async () => {
        clearInterval(enrollInterval);
        await fetch('/api/receiver/eye-re-enroll', { method: 'POST' });
        await initEnrollmentStep();
        startEnrollCaptureBtn.disabled = false;
        startEnrollCaptureBtn.innerHTML = ICONS.camera + '<span>Start Eye Scan Capture</span>';
        showAlert('Enrollment buffer reset. Ready to capture again.', 'info');
    });

    // ==========================================
    // STEP 5: Live Eye Verification
    // ==========================================
    const verifyVideo = document.getElementById('verifyVideo');
    const verifyCanvas = document.getElementById('verifyCanvas');
    const livenessPrompt = document.getElementById('livenessPrompt');
    const simScoreLabel = document.getElementById('simScoreLabel');
    const simMeterBar = document.getElementById('simMeterBar');
    const eyeAttemptsLabel = document.getElementById('eyeAttemptsLabel');
    const verifyFeedback = document.getElementById('verifyFeedback');
    const startVerifyBtn = document.getElementById('startVerifyBtn');

    async function initVerificationStep() {
        await startCamera(verifyVideo);
        simScoreLabel.textContent = '0.00%';
        simMeterBar.style.width = '0%';
        verifyFeedback.innerHTML = `${ICONS.info}<span>Look into camera and blink naturally when prompted.</span>`;
    }

    startVerifyBtn.addEventListener('click', () => {
        startVerifyBtn.disabled = true;
        startVerifyBtn.innerHTML = ICONS.spinner + '<span>Verifying Biometrics...</span>';
        verifyInterval = setInterval(sendVerifyFrame, 400);
    });

    async function sendVerifyFrame() {
        const frameB64 = captureVideoFrameBase64(verifyVideo, verifyCanvas);
        if (!frameB64) return;

        try {
            const res = await fetch('/api/receiver/eye-verify-frame', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ frame: frameB64 })
            });

            const data = await window.parseJsonResponse(res);

            if (data.liveness_pending) {
                livenessPrompt.innerHTML = `<strong>Blink Now:</strong> ${escapeHtml(data.prompt)}`;
                verifyFeedback.innerHTML = `${ICONS.info}<span>${escapeHtml(data.prompt)}</span>`;
                return;
            }

            if (data.quality_error) {
                verifyFeedback.innerHTML = `${ICONS.alert}<span>${escapeHtml(data.message)}</span>`;
                return;
            }

            if (data.similarity !== undefined) {
                const simPct = Math.round(data.similarity * 100);
                simScoreLabel.textContent = `${simPct}%`;
                simMeterBar.style.width = `${Math.max(0, Math.min(100, simPct))}%`;
            }

            if (data.success && data.match) {
                clearInterval(verifyInterval);
                livenessPrompt.innerHTML = `<strong>Liveness Verified:</strong> Match confirmed`;
                verifyFeedback.innerHTML = `${ICONS.check}<span>${escapeHtml(data.message)}</span>`;
                showAlert('Biometric match confirmed. Unlocking confidential file.', 'success');
                stopCamera();
                setTimeout(() => {
                    setStep(6);
                    loadDecryptedData();
                }, 1000);
            } else {
                if (data.attempts_left !== undefined) {
                    eyeAttemptsLabel.textContent = `Verification Attempts Left: ${data.attempts_left}`;
                }
                if (data.locked || res.status === 423) {
                    clearInterval(verifyInterval);
                    verifyFeedback.innerHTML = `${ICONS.lock}<span>Maximum attempts exceeded. Transfer locked for 15 minutes.</span>`;
                    showLockoutScreen(data.message || '3 failed eye verification attempts exceeded. Locked for 15 minutes.');
                } else {
                    verifyFeedback.innerHTML = `${ICONS.alert}<span>${escapeHtml(data.message)}</span>`;
                    startVerifyBtn.disabled = false;
                    startVerifyBtn.innerHTML = ICONS.eye + '<span>Retry Live Eye Verification</span>';
                    clearInterval(verifyInterval);
                }
            }
        } catch (err) {
            verifyFeedback.innerHTML = `${ICONS.alert}<span>Verification error: ${escapeHtml(err.message)}</span>`;
        }
    }

    // ==========================================
    // STEP 6: Decrypted Data View & Download
    // ==========================================
    const decFileName = document.getElementById('decFileName');
    const decTimeLabel = document.getElementById('decTimeLabel');
    const decRecordCount = document.getElementById('decRecordCount');
    const tableHead = document.getElementById('tableHead');
    const tableBody = document.getElementById('tableBody');
    const downloadDecryptedBtn = document.getElementById('downloadDecryptedBtn');

    async function loadDecryptedData() {
        try {
            const res = await fetch('/api/receiver/view-data');
            const data = await window.parseJsonResponse(res);

            if (!data.success) {
                showAlert(`Decryption error: ${data.error}`);
                return;
            }

            decFileName.textContent = data.filename;
            decTimeLabel.textContent = `${data.dec_time_ms} ms (${data.cipher}-CBC)`;
            if (decRecordCount) decRecordCount.textContent = `${data.total_rows} records`;
            downloadDecryptedBtn.href = data.download_excel_url;

            tableHead.innerHTML = `<tr>${data.columns.map(col => `<th>${escapeHtml(col)}</th>`).join('')}</tr>`;
            tableBody.innerHTML = data.rows.map(row => {
                return `<tr>${data.columns.map(col => `<td>${escapeHtml(row[col])}</td>`).join('')}</tr>`;
            }).join('');

            showAlert(`File successfully decrypted in memory. ${data.total_rows} records loaded.`, 'success');
        } catch (err) {
            showAlert(`Failed to load decrypted data: ${err.message}`);
        }
    }
});
