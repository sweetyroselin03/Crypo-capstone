import { LiveChallengeSession } from './biometric_client.js';

function initReceiverPortal() {
    let activeStream = null;
    let challengeSession = null;
    let currentChallenge = null;
    let countdownInterval = null;
    let lockoutTimerInterval = null;
    let secretKeyData = null;
    let isKeyMasked = true;

    const ICONS = {
        check: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>',
        alert: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
        info: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>',
        spinner: '<svg class="icon icon-sm icon-spin" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>',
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
        5: document.getElementById('stepIndicator5')
    };

    const stepPanels = {
        1: document.getElementById('panelStep1'),
        2: document.getElementById('panelStep2'),
        3: document.getElementById('panelStep3'),
        4: document.getElementById('panelStep4'),
        5: document.getElementById('panelStep5')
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
        const match = /(\d+)\s*min/.exec(message || '');
        if (match) secondsLeft = parseInt(match[1], 10) * 60;

        if (lockoutTimerInterval) clearInterval(lockoutTimerInterval);
        const renderClock = () => {
            const m = Math.floor(secondsLeft / 60);
            const s = secondsLeft % 60;
            if (lockoutTimerText) {
                lockoutTimerText.textContent = `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')} remaining`;
            }
        };
        renderClock();
        lockoutTimerInterval = setInterval(() => {
            if (secondsLeft > 0) {
                secondsLeft--;
                renderClock();
            } else {
                clearInterval(lockoutTimerInterval);
            }
        }, 1000);
    }

    function setStep(stepNumber) {
        hideAlert();
        for (let i = 1; i <= 5; i++) {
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
                if (circle) circle.textContent = String(i);
                if (tag) tag.textContent = 'Active';
            } else {
                indicator.setAttribute('aria-disabled', 'true');
                if (circle) circle.textContent = String(i);
                if (tag) tag.textContent = 'Locked';
            }
        }
        window.scrollTo({ top: 0, behavior: 'smooth' });
    }

    async function stopCamera() {
        if (challengeSession) {
            challengeSession.stop();
            challengeSession = null;
        }
        if (activeStream) {
            activeStream.getTracks().forEach(track => track.stop());
            activeStream = null;
        }
    }

    async function startCamera(videoElement) {
        await stopCamera();
        try {
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                throw new Error('Browser camera API unavailable (requires HTTPS or localhost)');
            }
            const stream = await navigator.mediaDevices.getUserMedia({
                video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' }
            });
            videoElement.srcObject = stream;
            activeStream = stream;
            return true;
        } catch (err) {
            showAlert(`Camera permission denied or unavailable: ${err.message}. Grant webcam access to complete biometric verification.`, 'danger');
            return false;
        }
    }

    function captureVideoFrameBase64(videoElement, canvasElement) {
        if (!videoElement.videoWidth) return null;
        const maxW = 480;
        const scale = videoElement.videoWidth > maxW ? (maxW / videoElement.videoWidth) : 1;
        canvasElement.width = Math.max(1, Math.round(videoElement.videoWidth * scale));
        canvasElement.height = Math.max(1, Math.round(videoElement.videoHeight * scale));
        const ctx = canvasElement.getContext('2d');
        ctx.drawImage(videoElement, 0, 0, canvasElement.width, canvasElement.height);
        return canvasElement.toDataURL('image/jpeg', 0.72);
    }

    async function captureVideoBurst(videoElement, canvasElement, count = 4, gapMs = 95) {
        const frames = [];
        for (let i = 0; i < count; i++) {
            const f = captureVideoFrameBase64(videoElement, canvasElement);
            if (f) frames.push(f);
            if (i < count - 1) {
                await new Promise(r => setTimeout(r, gapMs));
            }
        }
        return frames;
    }

    // ==========================================
    // STEP 1: Select Transfer / Scan QR
    // ==========================================
    const confirmInboxTransferBtn = document.getElementById('confirmInboxTransferBtn');
    const qrVideo = document.getElementById('qrVideo');
    const qrCanvas = document.getElementById('qrCanvas');
    const startQrCameraBtn = document.getElementById('startQrCameraBtn');
    const stopQrCameraBtn = document.getElementById('stopQrCameraBtn');
    const qrFileInput = document.getElementById('qrFileInput');
    const qrDropText = document.getElementById('qrDropText');
    const qrRawText = document.getElementById('qrRawText');
    const submitQrTokenBtn = document.getElementById('submitQrTokenBtn');

    function handleStep1Success(data) {
        document.getElementById('step2TransferId').textContent = data.transfer_id;
        showAlert(`Transfer selected: ${data.transfer_id} (${data.cipher}-CBC, ${data.size_kb} KB)`, 'success');
        setTimeout(() => setStep(2), 400);
    }

    if (confirmInboxTransferBtn) {
        confirmInboxTransferBtn.addEventListener('click', async () => {
            const tid = confirmInboxTransferBtn.getAttribute('data-transfer-id');
            confirmInboxTransferBtn.disabled = true;
            try {
                const res = await fetch('/api/receiver/select-transfer', {
                    method: 'POST',
                    headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({ transfer_id: tid })
                });
                const data = await window.parseJsonResponse(res);
                if (data.success) {
                    handleStep1Success(data);
                } else if (res.status === 423) {
                    showLockoutScreen(data.error);
                } else {
                    showAlert(data.error || 'Could not select transfer.');
                    confirmInboxTransferBtn.disabled = false;
                }
            } catch (err) {
                showAlert(err.message);
                confirmInboxTransferBtn.disabled = false;
            }
        });
    }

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
                headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify({ qr_image_b64: frameB64 })
            })
            .then(res => window.parseJsonResponse(res).then(data => ({ status: res.status, data })))
            .then(({ status, data }) => {
                if (data.success) {
                    stopCamera();
                    handleStep1Success(data);
                } else if (status === 423) {
                    showLockoutScreen(data.error);
                } else if (status === 409 || status === 403 || data.qr_already_scanned) {
                    stopCamera();
                    startQrCameraBtn.style.display = 'inline-flex';
                    stopQrCameraBtn.style.display = 'none';
                    showAlert(data.error || 'This QR code has already been scanned. Please contact the sender.');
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

    function uploadQrFile(file) {
        if (!file) return;
        if (qrDropText) qrDropText.textContent = `Scanning ${file.name}...`;
        const formData = new FormData();
        formData.append('qr_image', file);

        fetch('/api/receiver/qr-scan', {
            method: 'POST',
            headers: window.csrfHeaders(),
            body: formData
        })
        .then(res => window.parseJsonResponse(res).then(data => ({ status: res.status, data })))
        .then(({ status, data }) => {
            if (data.success) {
                handleStep1Success(data);
            } else if (status === 423) {
                showLockoutScreen(data.error);
            } else {
                showAlert(`QR Scan error: ${data.error}`);
            }
        })
        .catch(err => showAlert(`QR Scan failed: ${err.message}`))
        .finally(() => {
            if (qrDropText) qrDropText.innerHTML = 'Drop QR PNG here, or <span class="highlight">browse</span>';
            qrFileInput.value = '';
        });
    }

    qrFileInput.addEventListener('change', () => {
        if (qrFileInput.files.length > 0) {
            uploadQrFile(qrFileInput.files[0]);
        }
    });

    const qrDropArea = document.getElementById('qrDropArea');
    if (qrDropArea) {
        qrDropArea.addEventListener('dragover', (e) => {
            e.preventDefault();
            qrDropArea.classList.add('drag-active');
        });
        qrDropArea.addEventListener('dragleave', () => {
            qrDropArea.classList.remove('drag-active');
        });
        qrDropArea.addEventListener('drop', (e) => {
            e.preventDefault();
            qrDropArea.classList.remove('drag-active');
            if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
                uploadQrFile(e.dataTransfer.files[0]);
            }
        });
    }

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
                headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify({ qr_payload: token })
            });
            const data = await window.parseJsonResponse(res);
            if (data.success) {
                handleStep1Success(data);
            } else if (res.status === 423) {
                showLockoutScreen(data.error);
            } else {
                showAlert(`Invalid QR Token: ${data.error}`);
            }
        } catch (err) {
            showAlert(`Submission failed: ${err.message}`);
        } finally {
            submitQrTokenBtn.disabled = false;
            submitQrTokenBtn.textContent = 'Submit QR Token';
        }
    });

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
        toggleRecvPwdBtn.setAttribute('aria-pressed', isHidden ? 'true' : 'false');
    });

    passwordForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        const pwd = receiverPassword.value.trim();
        if (!pwd) return;

        verifyPasswordBtn.disabled = true;
        verifyPasswordBtn.innerHTML = ICONS.spinner + '<span>Unwrapping Key...</span>';
        try {
            const res = await fetch('/api/receiver/verify-password', {
                method: 'POST',
                headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify({ password: pwd })
            });
            const data = await window.parseJsonResponse(res);
            if (data.success) {
                showAlert('Password verified. Proceeding to secret key reveal.', 'success');
                await loadSecretKey();
            } else if (res.status === 423 || (data.error || '').toLowerCase().includes('locked')) {
                attemptsLeftLabel.textContent = 'TRANSFER LOCKED (15 min).';
                attemptsLeftLabel.className = 'attempts-indicator text-danger';
                showLockoutScreen(data.error);
            } else {
                const match = /(\d+)\s*attempt/.exec(data.error || '');
                if (match) attemptsLeftLabel.textContent = `Attempts remaining: ${match[1]}`;
                showAlert(data.error || 'Password verification failed');
            }
        } catch (err) {
            showAlert(`Password verification failed: ${err.message}`);
        } finally {
            verifyPasswordBtn.disabled = false;
            verifyPasswordBtn.textContent = 'Verify & Unwrap Key';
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
    const proceedToVerifyBtn = document.getElementById('proceedToVerifyBtn');

    async function loadSecretKey() {
        try {
            const res = await fetch('/api/receiver/secret-key');
            const data = await window.parseJsonResponse(res);
            if (!data.success) {
                showAlert(`Failed to retrieve secret key: ${data.error}`);
                return;
            }
            secretKeyData = data;
            if (data.challenge_id && data.challenge_type) {
                currentChallenge = {
                    id: data.challenge_id,
                    type: data.challenge_type,
                    prompt: data.challenge_prompt
                };
            }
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
            revealKeyBtn.textContent = 'Reveal Key';
        } else {
            keyVal.textContent = secretKeyData.key_hex;
            ivVal.textContent = secretKeyData.iv_hex;
            keyVal.classList.remove('masked-code');
            ivVal.classList.remove('masked-code');
            revealKeyBtn.textContent = 'Mask Key';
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
                throw new Error('Clipboard unavailable');
            }
            copyKeyBtn.textContent = 'Copied';
            if (window.showToast) window.showToast('Key hex copied to clipboard.', 'info');
            setTimeout(() => {
                copyKeyBtn.textContent = 'Copy Key Hex';
            }, 2000);
        } catch (err) {
            showAlert('Clipboard access blocked. Reveal and copy manually.', 'info');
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
            countdownBar.style.width = `${Math.max(0, (remaining / totalSeconds) * 100)}%`;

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

    proceedToVerifyBtn.addEventListener('click', async () => {
        if (countdownInterval) clearInterval(countdownInterval);
        setStep(4);
        await initVerificationStep();
    });

    // ==========================================
    // STEP 4: Live Biometric Verification Only
    // ==========================================
    const verifyVideo = document.getElementById('verifyVideo');
    const verifyOverlayCanvas = document.getElementById('verifyOverlayCanvas');
    const verifyCanvas = document.getElementById('verifyCanvas');
    const livenessPrompt = document.getElementById('livenessPrompt');
    const simScoreLabel = document.getElementById('simScoreLabel');
    const simMeterBar = document.getElementById('simMeterBar');
    const verifyDistanceBadge = document.getElementById('verifyDistanceBadge');
    const verifyLightingBadge = document.getElementById('verifyLightingBadge');
    const verifyCountdownBadge = document.getElementById('verifyCountdownBadge');
    const liveEarLabel = document.getElementById('liveEarLabel');
    const liveEarBar = document.getElementById('liveEarBar');
    const eyeAttemptsLabel = document.getElementById('eyeAttemptsLabel');
    const verifyFeedback = document.getElementById('verifyFeedback');
    const startVerifyBtn = document.getElementById('startVerifyBtn');

    async function ensureChallenge() {
        if (currentChallenge && currentChallenge.id) return currentChallenge;
        const res = await fetch('/api/receiver/challenge', {
            method: 'POST',
            headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
            body: JSON.stringify({ scope: 'verify' })
        });
        const data = await window.parseJsonResponse(res);
        currentChallenge = {
            id: data.challenge_id,
            type: data.challenge_type,
            prompt: data.prompt
        };
        return currentChallenge;
    }

    async function initVerificationStep() {
        await startCamera(verifyVideo);
        if (simScoreLabel) simScoreLabel.textContent = '0.00%';
        if (simMeterBar) simMeterBar.style.width = '0%';
        if (liveEarLabel) liveEarLabel.textContent = '-';
        if (liveEarBar) liveEarBar.style.width = '0%';
        if (verifyCountdownBadge) verifyCountdownBadge.style.display = 'none';
        const ch = await ensureChallenge().catch(() => null);
        if (ch && livenessPrompt) {
            livenessPrompt.innerHTML = `<strong>Prompt:</strong> ${escapeHtml(ch.prompt)}`;
        }
        verifyFeedback.textContent = 'Click Start Live Verification and follow the prompt.';
    }

    startVerifyBtn.addEventListener('click', async () => {
        if (!activeStream) {
            const ok = await startCamera(verifyVideo);
            if (!ok) return;
        }
        const ch = await ensureChallenge().catch(() => ({ id: null, type: 'BLINK_ONCE', prompt: 'Blink naturally once.' }));
        startVerifyBtn.disabled = true;
        startVerifyBtn.innerHTML = ICONS.spinner + '<span>Checking Liveness...</span>';
        verifyFeedback.textContent = ch.prompt;

        const livenessMode = (window.RECEIVER_INIT && window.RECEIVER_INIT.livenessMode) || 'strict';
        if (challengeSession) challengeSession.stop();
        challengeSession = new LiveChallengeSession({
            videoEl: verifyVideo,
            capCanvas: verifyCanvas,
            overlayCanvas: verifyOverlayCanvas,
            challengeType: ch.type,
            livenessMode,
            onStatus: (st) => {
                livenessPrompt.innerHTML = st.blinkDetected
                    ? `<strong>Blink detected!</strong> ${escapeHtml(st.message)}`
                    : `<strong>${escapeHtml(ch.prompt)}</strong>`;
                verifyFeedback.textContent = st.message;
                if (liveEarLabel && st.ear !== undefined) {
                    const baseTxt = st.baselineEar ? ` / base ${st.baselineEar.toFixed(3)}` : '';
                    liveEarLabel.textContent = `${st.ear.toFixed(3)}${baseTxt}${st.blinkDetected ? ' (Blink detected!)' : ''}`;
                }
                if (liveEarBar && st.ear !== undefined) {
                    const pct = Math.max(0, Math.min(100, Math.round((st.ear / 0.36) * 100)));
                    liveEarBar.style.width = `${pct}%`;
                }
                if (verifyCountdownBadge) {
                    if (st.countdown !== undefined) {
                        verifyCountdownBadge.style.display = 'inline-flex';
                        verifyCountdownBadge.textContent = `${st.countdown}s`;
                    } else {
                        verifyCountdownBadge.style.display = 'none';
                    }
                }
                if (verifyDistanceBadge && st.distance) {
                    verifyDistanceBadge.textContent = `Distance: ${st.distance}`;
                    verifyDistanceBadge.className = st.distance === 'OK' ? 'badge badge-success' : 'badge badge-warning';
                }
                if (verifyLightingBadge && st.lighting) {
                    verifyLightingBadge.textContent = `Lighting: ${st.lighting}`;
                    verifyLightingBadge.className = st.lighting === 'OK' ? 'badge badge-success' : 'badge badge-warning';
                }
            },
            onError: (msg) => {
                if (verifyCountdownBadge) verifyCountdownBadge.style.display = 'none';
                verifyFeedback.textContent = msg;
                startVerifyBtn.disabled = false;
                startVerifyBtn.textContent = 'Retry Live Verification';
            },
            onComplete: async (burst) => {
                if (verifyCountdownBadge) verifyCountdownBadge.style.display = 'none';
                verifyFeedback.textContent = 'Verifying challenge & 1:1 identity on server...';
                try {
                    const res = await fetch('/api/receiver/eye-verify-frame', {
                        method: 'POST',
                        headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                        body: JSON.stringify({
                            frames: burst.frames,
                            timestamps: burst.timestamps,
                            client_trace: burst.client_trace || null,
                            challenge_id: ch.id,
                            burst: true,
                            mirrored: false
                        })
                    });
                    const data = await window.parseJsonResponse(res);

                    if (data.similarity !== undefined && simScoreLabel && simMeterBar) {
                        const simPct = Math.round(data.similarity * 100);
                        simScoreLabel.textContent = `${simPct}%`;
                        simMeterBar.style.width = `${Math.max(0, Math.min(100, simPct))}%`;
                    }

                    if (data.success && data.match) {
                        livenessPrompt.innerHTML = '<strong>Liveness Verified:</strong> Identity confirmed';
                        verifyFeedback.textContent = data.message;
                        showAlert('Biometric match confirmed. Decrypting file...', 'success');
                        await stopCamera();
                        setTimeout(() => {
                            setStep(5);
                            loadDecryptedData();
                        }, 700);
                    } else {
                        currentChallenge = data.next_challenge || null;
                        if (data.attempts_left !== undefined) {
                            eyeAttemptsLabel.textContent = `Verification Attempts Left: ${data.attempts_left}`;
                        }
                        if (data.locked || res.status === 423) {
                            showLockoutScreen(data.message || '3 failed verification attempts exceeded. Locked for 15 minutes.');
                        } else {
                            verifyFeedback.textContent = data.message || 'Verification failed.';
                            startVerifyBtn.disabled = false;
                            startVerifyBtn.textContent = 'Retry Live Verification';
                        }
                    }
                } catch (err) {
                    verifyFeedback.textContent = `Verification error: ${err.message}`;
                    startVerifyBtn.disabled = false;
                    startVerifyBtn.textContent = 'Retry Live Verification';
                }
            }
        });
        await challengeSession.start();
    });

    // ==========================================
    // STEP 5: Safe Preview & Attachment Download
    // ==========================================
    const decFileName = document.getElementById('decFileName');
    const decMimeLabel = document.getElementById('decMimeLabel');
    const decSizeLabel = document.getElementById('decSizeLabel');
    const decTimeLabel = document.getElementById('decTimeLabel');
    const downloadDecryptedBtn = document.getElementById('downloadDecryptedBtn');
    const previewContainer = document.getElementById('previewContainer');

    async function loadDecryptedData() {
        try {
            const res = await fetch('/api/receiver/view-data');
            const data = await window.parseJsonResponse(res);
            if (!data.success) {
                showAlert(`Decryption error: ${data.error}`);
                return;
            }

            decFileName.textContent = data.filename;
            decMimeLabel.textContent = data.mime_type;
            decSizeLabel.textContent = `${data.size_kb} KB`;
            decTimeLabel.textContent = `${data.dec_time_ms} ms (${data.cipher}-CBC)`;
            downloadDecryptedBtn.href = data.download_url;
            downloadDecryptedBtn.download = data.filename;

            previewContainer.innerHTML = '';

            if (data.preview_mode === 'image' && data.preview_url) {
                const img = document.createElement('img');
                img.src = data.preview_url;
                img.alt = data.filename;
                img.className = 'preview-image';
                previewContainer.appendChild(img);
            } else if (data.preview_mode === 'pdf' && data.preview_url) {
                const frame = document.createElement('iframe');
                frame.src = data.preview_url;
                frame.title = data.filename;
                frame.className = 'preview-pdf';
                previewContainer.appendChild(frame);
            } else if (data.preview_mode === 'text') {
                const pre = document.createElement('pre');
                pre.className = 'preview-text-box';
                pre.textContent = data.text_content || '';
                previewContainer.appendChild(pre);
            } else if (data.preview_mode === 'table' && Array.isArray(data.columns)) {
                const wrap = document.createElement('div');
                wrap.className = 'table-container';
                wrap.setAttribute('tabindex', '0');
                const table = document.createElement('table');
                table.className = 'data-table';
                const thead = document.createElement('thead');
                const headRow = document.createElement('tr');
                data.columns.forEach(c => {
                    const th = document.createElement('th');
                    th.textContent = c;
                    headRow.appendChild(th);
                });
                thead.appendChild(headRow);
                const tbody = document.createElement('tbody');
                (data.rows || []).forEach(r => {
                    const tr = document.createElement('tr');
                    data.columns.forEach(c => {
                        const td = document.createElement('td');
                        td.textContent = r[c] === undefined || r[c] === null ? '' : String(r[c]);
                        tr.appendChild(td);
                    });
                    tbody.appendChild(tr);
                });
                table.append(thead, tbody);
                wrap.appendChild(table);
                previewContainer.appendChild(wrap);
            } else {
                const box = document.createElement('div');
                box.className = 'security-notice info-notice';
                box.textContent = 'Inline preview is disabled for this file type (including HTML/SVG and binary archives) for security. Use the Download File button above to save the verified decrypted file.';
                previewContainer.appendChild(box);
            }

            showAlert(`File decrypted in memory and verified (${data.filename}).`, 'success');
        } catch (err) {
            showAlert(`Failed to load decrypted file: ${err.message}`);
        }
    }
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initReceiverPortal);
} else {
    initReceiverPortal();
}
