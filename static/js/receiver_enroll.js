document.addEventListener('DOMContentLoaded', () => {
    const cfg = window.ENROLL_CONFIG || { alreadyEnrolled: false, targetFrames: 20 };
    const RING_CIRCUMFERENCE = 163.36;

    let activeStream = null;
    let enrollInterval = null;
    let verifyInterval = null;

    const enrollAlert = document.getElementById('enrollAlert');
    const enrollmentCaptureSection = document.getElementById('enrollmentCaptureSection');
    const enrollVideo = document.getElementById('enrollVideo');
    const enrollCanvas = document.getElementById('enrollCanvas');
    const enrollProgressRing = document.getElementById('enrollProgressRing');
    const enrollProgressLabel = document.getElementById('enrollProgressLabel');
    const enrollProgressBar = document.getElementById('enrollProgressBar');
    const enrollFeedback = document.getElementById('enrollFeedback');
    const sharpnessBadge = document.getElementById('sharpnessBadge');
    const lightingBadge = document.getElementById('lightingBadge');
    const livenessEnrollBadge = document.getElementById('livenessEnrollBadge');
    const startEnrollCaptureBtn = document.getElementById('startEnrollCaptureBtn');
    const resetEnrollBufferBtn = document.getElementById('resetEnrollBufferBtn');

    // Re-auth controls (only present when alreadyEnrolled is true)
    const reauthPasswordForm = document.getElementById('reauthPasswordForm');
    const reauthPasswordInput = document.getElementById('reauthPasswordInput');
    const reauthVerifyBox = document.getElementById('reauthVerifyBox');
    const verifyExistingVideo = document.getElementById('verifyExistingVideo');
    const verifyExistingCanvas = document.getElementById('verifyExistingCanvas');
    const reauthLivenessPrompt = document.getElementById('reauthLivenessPrompt');
    const reauthFeedback = document.getElementById('reauthFeedback');
    const startVerifyExistingBtn = document.getElementById('startVerifyExistingBtn');
    const unlockedManageActions = document.getElementById('unlockedManageActions');
    const startReEnrollModeBtn = document.getElementById('startReEnrollModeBtn');
    const deleteTemplateBtn = document.getElementById('deleteTemplateBtn');

    function showAlert(msg, type = 'danger') {
        if (!enrollAlert) return;
        enrollAlert.className = `alert-box alert-${type}`;
        enrollAlert.textContent = msg;
        enrollAlert.style.display = 'flex';
        enrollAlert.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }

    async function stopCamera() {
        if (activeStream) {
            activeStream.getTracks().forEach(t => t.stop());
            activeStream = null;
        }
        if (enrollInterval) {
            clearInterval(enrollInterval);
            enrollInterval = null;
        }
        if (verifyInterval) {
            clearInterval(verifyInterval);
            verifyInterval = null;
        }
    }

    async function startCamera(videoEl) {
        await stopCamera();
        try {
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                throw new Error('Webcam API unavailable. Use HTTPS or localhost.');
            }
            const stream = await navigator.mediaDevices.getUserMedia({
                video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' }
            });
            videoEl.srcObject = stream;
            activeStream = stream;
            return true;
        } catch (err) {
            showAlert(`Camera permission denied or unavailable: ${err.message}. Grant webcam access to enroll eyes.`, 'danger');
            return false;
        }
    }

    function captureFrame(videoEl, canvasEl) {
        if (!videoEl || !videoEl.videoWidth) return null;
        canvasEl.width = videoEl.videoWidth;
        canvasEl.height = videoEl.videoHeight;
        const ctx = canvasEl.getContext('2d');
        ctx.drawImage(videoEl, 0, 0, canvasEl.width, canvasEl.height);
        return canvasEl.toDataURL('image/jpeg', 0.85);
    }

    function updateProgress(captured, target) {
        const pct = Math.min(100, Math.round((captured / target) * 100));
        enrollProgressBar.style.width = `${pct}%`;
        enrollProgressBar.textContent = `${pct}%`;
        enrollProgressLabel.textContent = `Captured ${captured} / ${target} quality frames`;
        if (enrollProgressRing) {
            enrollProgressRing.style.strokeDashoffset = String(RING_CIRCUMFERENCE - (pct / 100) * RING_CIRCUMFERENCE);
        }
    }

    // Re-auth gate for existing enrolled template
    if (reauthPasswordForm) {
        reauthPasswordForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            try {
                const res = await fetch('/api/receiver/enroll/authorize-change', {
                    method: 'POST',
                    headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({ password: reauthPasswordInput.value })
                });
                const data = await window.parseJsonResponse(res);
                if (!data.success) {
                    showAlert(data.error || 'Password verification failed.');
                    return;
                }
                showAlert(data.message, 'info');
                reauthVerifyBox.style.display = 'block';
                await startCamera(verifyExistingVideo);
            } catch (err) {
                showAlert(err.message);
            }
        });
    }

    if (startVerifyExistingBtn) {
        startVerifyExistingBtn.addEventListener('click', async () => {
            if (!activeStream) {
                const ok = await startCamera(verifyExistingVideo);
                if (!ok) return;
            }
            startVerifyExistingBtn.disabled = true;
            verifyInterval = setInterval(async () => {
                const frame = captureFrame(verifyExistingVideo, verifyExistingCanvas);
                if (!frame) return;
                try {
                    const res = await fetch('/api/receiver/enroll/verify-existing-frame', {
                        method: 'POST',
                        headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                        body: JSON.stringify({ frame })
                    });
                    const data = await window.parseJsonResponse(res);
                    if (data.liveness_pending) {
                        reauthLivenessPrompt.innerHTML = `<strong>Blink Now:</strong> ${data.prompt}`;
                        reauthFeedback.textContent = data.prompt;
                        return;
                    }
                    if (data.quality_error) {
                        reauthFeedback.textContent = data.message;
                        return;
                    }
                    if (data.success && data.match) {
                        clearInterval(verifyInterval);
                        verifyInterval = null;
                        await stopCamera();
                        reauthFeedback.textContent = data.message;
                        unlockedManageActions.style.display = 'flex';
                        showAlert(data.message, 'success');
                    } else {
                        clearInterval(verifyInterval);
                        verifyInterval = null;
                        startVerifyExistingBtn.disabled = false;
                        reauthFeedback.textContent = data.message || 'Existing eye scan did not match.';
                        showAlert(data.message || 'Existing eye scan verification failed.');
                    }
                } catch (err) {
                    clearInterval(verifyInterval);
                    startVerifyExistingBtn.disabled = false;
                    showAlert(err.message);
                }
            }, 400);
        });
    }

    if (startReEnrollModeBtn) {
        startReEnrollModeBtn.addEventListener('click', async () => {
            enrollmentCaptureSection.style.display = 'block';
            updateProgress(0, cfg.targetFrames);
            await startCamera(enrollVideo);
            enrollmentCaptureSection.scrollIntoView({ behavior: 'smooth' });
        });
    }

    if (deleteTemplateBtn) {
        deleteTemplateBtn.addEventListener('click', async () => {
            try {
                const res = await fetch('/api/receiver/enroll/delete', {
                    method: 'POST',
                    headers: window.csrfHeaders()
                });
                const data = await window.parseJsonResponse(res);
                if (data.success) {
                    showAlert('Enrolled eye template deleted. Reloading profile...', 'info');
                    setTimeout(() => window.location.reload(), 800);
                } else {
                    showAlert(data.error || 'Could not delete template.');
                }
            } catch (err) {
                showAlert(err.message);
            }
        });
    }

    async function runEnrollFrame() {
        const frame = captureFrame(enrollVideo, enrollCanvas);
        if (!frame) return;
        try {
            const res = await fetch('/api/receiver/enroll/frame', {
                method: 'POST',
                headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify({ frame })
            });
            const data = await window.parseJsonResponse(res);
            if (data.quality_error) {
                const msg = data.message || 'Low quality frame';
                enrollFeedback.textContent = msg;
                if (sharpnessBadge) {
                    const blurry = msg.toLowerCase().includes('blur');
                    sharpnessBadge.className = blurry ? 'badge badge-warning' : 'badge badge-success';
                    sharpnessBadge.textContent = blurry ? 'Sharpness: Too Blurry' : 'Sharpness: OK';
                }
                if (lightingBadge) {
                    const badLight = msg.toLowerCase().includes('dark') || msg.toLowerCase().includes('overexposed');
                    lightingBadge.className = badLight ? 'badge badge-warning' : 'badge badge-success';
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
                if (livenessEnrollBadge) {
                    livenessEnrollBadge.className = data.liveness_passed ? 'badge badge-success' : 'badge badge-warning';
                    livenessEnrollBadge.textContent = data.liveness_passed ? 'Blink Check: Confirmed' : 'Blink Check: Blink Naturally Once';
                }
                updateProgress(data.captured, data.target);
                enrollFeedback.textContent = data.message;

                if (data.captured >= data.target && data.liveness_passed) {
                    clearInterval(enrollInterval);
                    enrollInterval = null;
                    await finalizeEnrollment();
                }
            } else {
                enrollFeedback.textContent = data.error || 'Frame rejected';
            }
        } catch (err) {
            enrollFeedback.textContent = `Error: ${err.message}`;
        }
    }

    async function finalizeEnrollment() {
        enrollFeedback.textContent = 'Encrypting centroid biometric template with AES-256-GCM...';
        try {
            const res = await fetch('/api/receiver/enroll/complete', {
                method: 'POST',
                headers: window.csrfHeaders()
            });
            const data = await window.parseJsonResponse(res);
            if (data.success) {
                await stopCamera();
                showAlert(data.message, 'success');
                setTimeout(() => {
                    window.location.href = data.redirect_url || '/receiver/inbox';
                }, 1000);
            } else {
                showAlert(data.error || 'Enrollment incomplete.');
                startEnrollCaptureBtn.disabled = false;
            }
        } catch (err) {
            showAlert(err.message);
            startEnrollCaptureBtn.disabled = false;
        }
    }

    if (startEnrollCaptureBtn) {
        startEnrollCaptureBtn.addEventListener('click', async () => {
            if (!activeStream) {
                const ok = await startCamera(enrollVideo);
                if (!ok) return;
            }
            startEnrollCaptureBtn.disabled = true;
            enrollInterval = setInterval(runEnrollFrame, 350);
        });
    }

    if (resetEnrollBufferBtn) {
        resetEnrollBufferBtn.addEventListener('click', async () => {
            if (enrollInterval) {
                clearInterval(enrollInterval);
                enrollInterval = null;
            }
            await fetch('/api/receiver/enroll/reset-buffer', {
                method: 'POST',
                headers: window.csrfHeaders()
            });
            updateProgress(0, cfg.targetFrames);
            if (livenessEnrollBadge) {
                livenessEnrollBadge.className = 'badge badge-primary';
                livenessEnrollBadge.textContent = 'Blink Check: Pending';
            }
            startEnrollCaptureBtn.disabled = false;
            enrollFeedback.textContent = 'Capture buffer reset. Ready to capture again.';
        });
    }
});
