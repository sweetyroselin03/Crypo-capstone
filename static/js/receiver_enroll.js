document.addEventListener('DOMContentLoaded', () => {
    const cfg = window.ENROLL_CONFIG || { alreadyEnrolled: false, targetFrames: 20 };
    const RING_CIRCUMFERENCE = 163.36;

    let activeStream = null;
    let pollingEnroll = false;
    let enrollTimer = null;
    let pollingVerify = false;
    let verifyTimer = null;
    let isFinalizing = false;
    let lastCapturedCount = 0;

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
    const enrollLivenessInline = document.getElementById('enrollLivenessInline');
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
        pollingEnroll = false;
        pollingVerify = false;
        if (enrollTimer) {
            clearTimeout(enrollTimer);
            enrollTimer = null;
        }
        if (verifyTimer) {
            clearTimeout(verifyTimer);
            verifyTimer = null;
        }
        if (activeStream) {
            activeStream.getTracks().forEach(t => t.stop());
            activeStream = null;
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
        lastCapturedCount = captured;
        const pct = Math.min(100, Math.round((captured / target) * 100));
        enrollProgressBar.style.width = `${pct}%`;
        enrollProgressBar.textContent = `${pct}%`;
        enrollProgressLabel.textContent = `Captured ${captured} / ${target} quality frames`;
        if (enrollProgressRing) {
            enrollProgressRing.style.strokeDashoffset = String(RING_CIRCUMFERENCE - (pct / 100) * RING_CIRCUMFERENCE);
        }
    }

    function updateBlinkBadges(passed, promptText) {
        const cls = passed ? 'badge badge-success' : 'badge badge-warning';
        const txt = passed ? 'Blink Check: Confirmed' : 'Blink Check: Blink Naturally Once';
        if (livenessEnrollBadge) {
            livenessEnrollBadge.className = cls;
            livenessEnrollBadge.textContent = txt;
        }
        if (enrollLivenessInline) {
            enrollLivenessInline.className = cls;
            enrollLivenessInline.textContent = txt;
        }
        if (promptText && enrollFeedback && !passed && lastCapturedCount >= cfg.targetFrames) {
            enrollFeedback.textContent = `20/20 frames captured — ${promptText}`;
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
                if (data.legacy_upgrade) {
                    unlockedManageActions.style.display = 'flex';
                } else {
                    reauthVerifyBox.style.display = 'block';
                    await startCamera(verifyExistingVideo);
                }
            } catch (err) {
                showAlert(err.message);
            }
        });
    }

    async function verifyExistingLoop() {
        if (!pollingVerify) return;
        const frame = captureFrame(verifyExistingVideo, verifyExistingCanvas);
        if (frame) {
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
                } else if (data.quality_error) {
                    reauthFeedback.textContent = data.message;
                } else if (data.success && data.match) {
                    pollingVerify = false;
                    await stopCamera();
                    reauthFeedback.textContent = data.message;
                    unlockedManageActions.style.display = 'flex';
                    showAlert(data.message, 'success');
                    return;
                } else {
                    pollingVerify = false;
                    startVerifyExistingBtn.disabled = false;
                    reauthFeedback.textContent = data.message || 'Existing eye scan did not match.';
                    showAlert(data.message || 'Existing eye scan verification failed.');
                    return;
                }
            } catch (err) {
                pollingVerify = false;
                startVerifyExistingBtn.disabled = false;
                showAlert(err.message);
                return;
            }
        }
        if (pollingVerify) {
            verifyTimer = setTimeout(verifyExistingLoop, 150);
        }
    }

    if (startVerifyExistingBtn) {
        startVerifyExistingBtn.addEventListener('click', async () => {
            if (!activeStream) {
                const ok = await startCamera(verifyExistingVideo);
                if (!ok) return;
            }
            startVerifyExistingBtn.disabled = true;
            pollingVerify = true;
            verifyExistingLoop();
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

    async function enrollLoop() {
        if (!pollingEnroll || isFinalizing) return;
        const frame = captureFrame(enrollVideo, enrollCanvas);
        if (frame) {
            try {
                const res = await fetch('/api/receiver/enroll/frame', {
                    method: 'POST',
                    headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({ frame })
                });
                const data = await window.parseJsonResponse(res);
                if (data.quality_error) {
                    const msg = data.message || 'Low quality frame';
                    enrollFeedback.textContent = lastCapturedCount >= cfg.targetFrames
                        ? `${msg} (20/20 frames captured — hold steady in good lighting and blink naturally once to save.)`
                        : msg;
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
                } else if (data.success) {
                    if (sharpnessBadge) {
                        sharpnessBadge.className = 'badge badge-success';
                        sharpnessBadge.textContent = 'Sharpness: Good';
                    }
                    if (lightingBadge) {
                        lightingBadge.className = 'badge badge-success';
                        lightingBadge.textContent = 'Lighting: Good';
                    }
                    updateProgress(data.captured, data.target);
                    updateBlinkBadges(data.liveness_passed, data.liveness_prompt);

                    if (data.captured >= data.target && !data.liveness_passed) {
                        enrollFeedback.textContent = `20/20 frames captured — ${data.liveness_prompt || 'Blink naturally once to save your template!'}`;
                    } else {
                        enrollFeedback.textContent = data.message;
                    }

                    if (data.captured >= data.target && data.liveness_passed) {
                        pollingEnroll = false;
                        await finalizeEnrollment();
                        return;
                    }
                } else {
                    enrollFeedback.textContent = data.error || 'Frame rejected';
                }
            } catch (err) {
                enrollFeedback.textContent = `Error: ${err.message}`;
            }
        }
        if (pollingEnroll && !isFinalizing) {
            enrollTimer = setTimeout(enrollLoop, 120);
        }
    }

    async function finalizeEnrollment() {
        if (isFinalizing) return;
        isFinalizing = true;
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
                window.location.href = data.redirect_url || '/receiver/inbox';
            } else {
                isFinalizing = false;
                showAlert(data.error || 'Enrollment incomplete.');
                startEnrollCaptureBtn.disabled = false;
            }
        } catch (err) {
            isFinalizing = false;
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
            isFinalizing = false;
            startEnrollCaptureBtn.disabled = true;
            pollingEnroll = true;
            enrollLoop();
        });
    }

    if (resetEnrollBufferBtn) {
        resetEnrollBufferBtn.addEventListener('click', async () => {
            pollingEnroll = false;
            isFinalizing = false;
            if (enrollTimer) {
                clearTimeout(enrollTimer);
                enrollTimer = null;
            }
            await fetch('/api/receiver/enroll/reset-buffer', {
                method: 'POST',
                headers: window.csrfHeaders()
            });
            updateProgress(0, cfg.targetFrames);
            updateBlinkBadges(false, null);
            if (livenessEnrollBadge) {
                livenessEnrollBadge.className = 'badge badge-primary';
                livenessEnrollBadge.textContent = 'Blink Check: Pending';
            }
            if (enrollLivenessInline) {
                enrollLivenessInline.className = 'badge badge-primary';
                enrollLivenessInline.textContent = 'Blink Check: Pending';
            }
            startEnrollCaptureBtn.disabled = false;
            enrollFeedback.textContent = 'Capture buffer reset. Ready to capture again.';
        });
    }
});
