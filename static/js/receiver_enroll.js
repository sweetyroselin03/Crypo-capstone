import {
    getClientFaceLandmarker,
    analyzeLandmarks,
    captureRawJpeg,
    drawGuideOverlay,
    LiveChallengeSession
} from './biometric_client.js';

function initEnrollPage() {
    const cfg = window.ENROLL_CONFIG || { alreadyEnrolled: false, targetFrames: 18 };
    const RING_CIRCUMFERENCE = 163.36;

    const GUIDED_POSES = [
        { key: 'STRAIGHT', label: '1. Look straight at the camera', minFrames: 3, match: (m) => Math.abs(m.yawDeg) <= 10 && Math.abs(m.pitchDeg) <= 10 },
        { key: 'LEFT', label: '2. Turn head slightly LEFT', minFrames: 3, match: (m) => m.yawDeg >= 6 },
        { key: 'RIGHT', label: '3. Turn head slightly RIGHT', minFrames: 3, match: (m) => m.yawDeg <= -6 },
        { key: 'UP', label: '4. Tilt chin slightly UP', minFrames: 3, match: (m) => m.pitchDeg >= 4.5 },
        { key: 'DOWN', label: '5. Tilt chin slightly DOWN', minFrames: 3, match: (m) => m.pitchDeg <= -4.5 },
        { key: 'CLOSER', label: '6. Move slightly CLOSER & blink once', minFrames: 3, match: (m) => m.interocularRatio >= 0.21 }
    ];

    let activeStream = null;
    let pollingEnroll = false;
    let enrollRafId = null;
    let verifySession = null;
    let isFinalizing = false;
    let lastCapturedCount = 0;
    let currentChallenge = null;

    const enrollAlert = document.getElementById('enrollAlert');
    const enrollmentCaptureSection = document.getElementById('enrollmentCaptureSection');
    const enrollVideo = document.getElementById('enrollVideo');
    const enrollOverlayCanvas = document.getElementById('enrollOverlayCanvas');
    const enrollCanvas = document.getElementById('enrollCanvas');
    const enrollGuideOverlay = document.getElementById('enrollGuideOverlay');
    const enrollProgressRing = document.getElementById('enrollProgressRing');
    const enrollProgressLabel = document.getElementById('enrollProgressLabel');
    const enrollProgressBar = document.getElementById('enrollProgressBar');
    const enrollFeedback = document.getElementById('enrollFeedback');
    const distanceBadge = document.getElementById('distanceBadge');
    const sharpnessBadge = document.getElementById('sharpnessBadge');
    const lightingBadge = document.getElementById('lightingBadge');
    const livenessEnrollBadge = document.getElementById('livenessEnrollBadge');
    const enrollLivenessInline = document.getElementById('enrollLivenessInline');
    const startEnrollCaptureBtn = document.getElementById('startEnrollCaptureBtn');
    const resetEnrollBufferBtn = document.getElementById('resetEnrollBufferBtn');
    const posePills = Array.from(document.querySelectorAll('#enrollPoseChecklist .pose-pill'));

    // Re-auth controls
    const reauthPasswordForm = document.getElementById('reauthPasswordForm');
    const reauthPasswordInput = document.getElementById('reauthPasswordInput');
    const reauthVerifyBox = document.getElementById('reauthVerifyBox');
    const verifyExistingVideo = document.getElementById('verifyExistingVideo');
    const reauthOverlayCanvas = document.getElementById('reauthOverlayCanvas');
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
        if (enrollRafId) {
            cancelAnimationFrame(enrollRafId);
            enrollRafId = null;
        }
        if (verifySession) {
            verifySession.stop();
            verifySession = null;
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
            showAlert(`Camera permission denied or unavailable: ${err.message}. Grant webcam access to enroll.`, 'danger');
            return false;
        }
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

    function updatePosePills(activeKey, doneSet) {
        posePills.forEach(pill => {
            const k = pill.getAttribute('data-pose');
            pill.classList.remove('active', 'done');
            if (doneSet.has(k)) pill.classList.add('done');
            else if (k === activeKey) pill.classList.add('active');
        });
    }

    function updateBlinkBadges(passed) {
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
    }

    function updateQualityBadges(distanceHint, brightness, sharpOk, sharpMsg) {
        if (distanceBadge) {
            if (distanceHint === 'move_closer') {
                distanceBadge.className = 'badge badge-warning';
                distanceBadge.textContent = 'Distance: Move Closer';
            } else if (distanceHint === 'move_farther') {
                distanceBadge.className = 'badge badge-warning';
                distanceBadge.textContent = 'Distance: Move Back';
            } else {
                distanceBadge.className = 'badge badge-success';
                distanceBadge.textContent = 'Distance: Good';
            }
        }
        if (lightingBadge) {
            if (brightness !== undefined && brightness < 30) {
                lightingBadge.className = 'badge badge-warning';
                lightingBadge.textContent = 'Lighting: Too Dark';
            } else if (brightness !== undefined && brightness > 230) {
                lightingBadge.className = 'badge badge-warning';
                lightingBadge.textContent = 'Lighting: Glare';
            } else {
                lightingBadge.className = 'badge badge-success';
                lightingBadge.textContent = 'Lighting: Good';
            }
        }
        if (sharpnessBadge) {
            sharpnessBadge.className = sharpOk ? 'badge badge-success' : 'badge badge-warning';
            sharpnessBadge.textContent = sharpOk ? 'Sharpness: Good' : (sharpMsg || 'Sharpness: Hold Still');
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
                    currentChallenge = { id: data.challenge_id, type: data.challenge_type, prompt: data.prompt };
                    reauthLivenessPrompt.innerHTML = `<strong>Prompt:</strong> ${data.prompt}`;
                    reauthVerifyBox.style.display = 'block';
                    await startCamera(verifyExistingVideo);
                }
            } catch (err) {
                showAlert(err.message);
            }
        });
    }

    async function launchExistingVerifyChallenge() {
        if (!activeStream) {
            const ok = await startCamera(verifyExistingVideo);
            if (!ok) return;
        }
        if (!currentChallenge) {
            const r = await fetch('/api/receiver/challenge', {
                method: 'POST',
                headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify({ scope: 'profile' })
            });
            const ch = await window.parseJsonResponse(r);
            currentChallenge = { id: ch.challenge_id, type: ch.challenge_type, prompt: ch.prompt };
        }
        startVerifyExistingBtn.disabled = true;
        reauthFeedback.textContent = currentChallenge.prompt;
        verifySession = new LiveChallengeSession({
            videoEl: verifyExistingVideo,
            capCanvas: verifyExistingCanvas,
            overlayCanvas: reauthOverlayCanvas,
            challengeType: currentChallenge.type,
            onStatus: (st) => {
                reauthLivenessPrompt.innerHTML = `<strong>${currentChallenge.prompt}</strong> (${st.message})`;
            },
            onError: (msg) => {
                startVerifyExistingBtn.disabled = false;
                reauthFeedback.textContent = msg;
                currentChallenge = null;
            },
            onComplete: async (burst) => {
                reauthFeedback.textContent = 'Verifying your existing identity on server...';
                try {
                    const res = await fetch('/api/receiver/enroll/verify-existing-frame', {
                        method: 'POST',
                        headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                        body: JSON.stringify({
                            frames: burst.frames,
                            timestamps: burst.timestamps,
                            client_trace: burst.client_trace || null,
                            challenge_id: currentChallenge.id,
                            burst: true,
                            mirrored: false
                        })
                    });
                    const data = await window.parseJsonResponse(res);
                    if (data.success && data.match) {
                        await stopCamera();
                        reauthFeedback.textContent = data.message;
                        unlockedManageActions.style.display = 'flex';
                        showAlert(data.message, 'success');
                    } else {
                        currentChallenge = data.next_challenge || null;
                        startVerifyExistingBtn.disabled = false;
                        reauthFeedback.textContent = data.message || 'Existing eye scan did not match.';
                        showAlert(data.message || 'Existing eye scan verification failed.');
                    }
                } catch (err) {
                    startVerifyExistingBtn.disabled = false;
                    showAlert(err.message);
                }
            }
        });
        await verifySession.start();
    }

    if (startVerifyExistingBtn) {
        startVerifyExistingBtn.addEventListener('click', launchExistingVerifyChallenge);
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
                    showAlert('Enrolled biometric template deleted. Reloading profile...', 'info');
                    setTimeout(() => window.location.reload(), 800);
                } else {
                    showAlert(data.error || 'Could not delete template.');
                }
            } catch (err) {
                showAlert(err.message);
            }
        });
    }

    async function runGuidedEnrollmentLoop() {
        const landmarker = await getClientFaceLandmarker();
        const streamStart = performance.now();
        let lastVideoTime = -1;
        let poseIdx = 0;
        let poseBatch = [];
        let poseCapturedCount = 0;
        const donePoses = new Set();
        let lastCapTs = 0;
        let lastServerState = { captured: 0, target: cfg.targetFrames, liveness_passed: false };
        let blinkInFlight = [];

        async function uploadBatch(frames, poseKey) {
            if (!frames.length) return null;
            const res = await fetch('/api/receiver/enroll/frame', {
                method: 'POST',
                headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify({ frames, pose: poseKey, mirrored: false, guided: true })
            });
            return await window.parseJsonResponse(res);
        }

        const stepFrame = async () => {
            if (!pollingEnroll || isFinalizing) return;
            if (document.hidden) {
                enrollFeedback.textContent = 'Tab hidden — enrollment paused. Return to this tab to continue.';
                setTimeout(() => { if (pollingEnroll) enrollRafId = requestAnimationFrame(stepFrame); }, 250);
                return;
            }

            const now = performance.now();
            if (now - streamStart < 1000) {
                if (enrollGuideOverlay) enrollGuideOverlay.textContent = 'Warming up camera (auto-exposure)...';
                enrollRafId = requestAnimationFrame(stepFrame);
                return;
            }

            // Fallback path if client WASM unavailable
            if (!landmarker) {
                const cap = captureRawJpeg(enrollVideo, enrollCanvas, 480, 0.78);
                if (cap && now - lastCapTs >= 250) {
                    lastCapTs = now;
                    try {
                        const data = await uploadBatch([cap.dataUrl], GUIDED_POSES[Math.min(poseIdx, GUIDED_POSES.length - 1)].key);
                        if (data && data.success) {
                            lastServerState = data;
                            updateProgress(data.captured, data.target);
                            updateBlinkBadges(data.liveness_passed);
                            if (data.captured >= data.target && data.liveness_passed) {
                                pollingEnroll = false;
                                await finalizeEnrollment();
                                return;
                            }
                        } else if (data && data.quality_error) {
                            enrollFeedback.textContent = data.message;
                        }
                    } catch (e) {
                        enrollFeedback.textContent = e.message;
                    }
                }
                enrollRafId = requestAnimationFrame(stepFrame);
                return;
            }

            if (enrollVideo.readyState >= 2 && enrollVideo.currentTime !== lastVideoTime) {
                lastVideoTime = enrollVideo.currentTime;
                let res = null;
                try { res = landmarker.detectForVideo(enrollVideo, now); } catch (_) { res = null; }

                if (!res || !res.faceLandmarks || res.faceLandmarks.length === 0) {
                    drawGuideOverlay(enrollOverlayCanvas, null, true, '#f59e0b');
                    if (enrollGuideOverlay) enrollGuideOverlay.textContent = 'No face found — center face in the oval.';
                    enrollRafId = requestAnimationFrame(stepFrame);
                    return;
                }

                const m = analyzeLandmarks(
                    res.faceLandmarks[0],
                    res.faceBlendshapes && res.faceBlendshapes[0],
                    enrollVideo.videoWidth || 640,
                    enrollVideo.videoHeight || 480
                );
                const curPose = GUIDED_POSES[Math.min(poseIdx, GUIDED_POSES.length - 1)];
                updatePosePills(curPose.key, donePoses);

                const distHint = m.interocularRatio < 0.13 ? 'move_closer' : (m.interocularRatio > 0.44 ? 'move_farther' : 'ok');
                const matchedPose = curPose.match(m);
                drawGuideOverlay(enrollOverlayCanvas, m, true, matchedPose && distHint === 'ok' ? '#10b981' : '#38bdf8');

                const needBlinkOnly = lastServerState.captured >= lastServerState.target && !lastServerState.liveness_passed;
                if (enrollGuideOverlay) {
                    enrollGuideOverlay.textContent = needBlinkOnly
                        ? 'All poses captured! Blink naturally once to complete.'
                        : curPose.label;
                }

                if (now - lastCapTs >= 130) {
                    const cap = captureRawJpeg(enrollVideo, enrollCanvas, 480, 0.78);
                    lastCapTs = now;
                    if (cap) {
                        updateQualityBadges(distHint, cap.brightness, true);
                        if (cap.brightness < 30) {
                            enrollFeedback.textContent = 'Too dark — add light facing your face.';
                        } else if (cap.brightness > 230) {
                            enrollFeedback.textContent = 'Overexposed — reduce bright glare behind you.';
                        } else if (needBlinkOnly) {
                            blinkInFlight.push(cap.dataUrl);
                            if (blinkInFlight.length >= 4) {
                                const batch = blinkInFlight.splice(0, 4);
                                const data = await uploadBatch(batch, 'CLOSER');
                                if (data && data.success) {
                                    lastServerState = data;
                                    updateProgress(data.captured, data.target);
                                    updateBlinkBadges(data.liveness_passed);
                                    if (data.captured >= data.target && data.liveness_passed) {
                                        pollingEnroll = false;
                                        await finalizeEnrollment();
                                        return;
                                    }
                                } else if (data && data.quality_error) {
                                    updateQualityBadges(distHint, cap.brightness, false, 'Hold Still');
                                    enrollFeedback.textContent = data.message;
                                }
                            }
                        } else if (distHint === 'ok' && (matchedPose || poseIdx >= GUIDED_POSES.length)) {
                            poseBatch.push(cap.dataUrl);
                            enrollFeedback.textContent = `Hold steady: ${curPose.label} (${poseCapturedCount + poseBatch.length}/${curPose.minFrames})`;
                            if (poseBatch.length >= 2) {
                                const toSend = poseBatch.splice(0, 2);
                                const data = await uploadBatch(toSend, curPose.key);
                                if (data && data.success) {
                                    lastServerState = data;
                                    poseCapturedCount += toSend.length;
                                    updateProgress(data.captured, data.target);
                                    updateBlinkBadges(data.liveness_passed);
                                    if (poseCapturedCount >= curPose.minFrames) {
                                        donePoses.add(curPose.key);
                                        poseIdx++;
                                        poseCapturedCount = 0;
                                    }
                                    if (data.captured >= data.target && data.liveness_passed) {
                                        updatePosePills('', new Set(GUIDED_POSES.map(p => p.key)));
                                        pollingEnroll = false;
                                        await finalizeEnrollment();
                                        return;
                                    }
                                } else if (data && data.quality_error) {
                                    updateQualityBadges(distHint, cap.brightness, false, 'Too Blurry');
                                    enrollFeedback.textContent = data.message;
                                }
                            }
                        } else {
                            enrollFeedback.textContent = distHint === 'move_closer'
                                ? 'Move closer so your face fills the oval guide.'
                                : (distHint === 'move_farther' ? 'Move back slightly from the camera.' : `Adjust angle: ${curPose.label}`);
                        }
                    }
                }
            }

            if (pollingEnroll && !isFinalizing) {
                enrollRafId = requestAnimationFrame(stepFrame);
            }
        };

        enrollRafId = requestAnimationFrame(stepFrame);
    }

    async function finalizeEnrollment() {
        if (isFinalizing) return;
        isFinalizing = true;
        enrollFeedback.textContent = 'Checking 1:N uniqueness & encrypting prototypes with AES-256-GCM...';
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
            runGuidedEnrollmentLoop();
        });
    }

    if (resetEnrollBufferBtn) {
        resetEnrollBufferBtn.addEventListener('click', async () => {
            pollingEnroll = false;
            isFinalizing = false;
            if (enrollRafId) {
                cancelAnimationFrame(enrollRafId);
                enrollRafId = null;
            }
            await fetch('/api/receiver/enroll/reset-buffer', {
                method: 'POST',
                headers: window.csrfHeaders()
            });
            updateProgress(0, cfg.targetFrames);
            updatePosePills('STRAIGHT', new Set());
            updateBlinkBadges(false);
            if (livenessEnrollBadge) {
                livenessEnrollBadge.className = 'badge badge-primary';
                livenessEnrollBadge.textContent = 'Blink Check: Pending';
            }
            if (enrollLivenessInline) {
                enrollLivenessInline.className = 'badge badge-primary';
                enrollLivenessInline.textContent = 'Blink Check: Pending';
            }
            startEnrollCaptureBtn.disabled = false;
            enrollFeedback.textContent = 'Capture buffer reset. Click Start Guided Enrollment.';
        });
    }

    window.addEventListener('beforeunload', () => { stopCamera(); });
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initEnrollPage);
} else {
    initEnrollPage();
}
