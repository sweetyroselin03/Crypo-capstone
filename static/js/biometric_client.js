/**
 * Client-side 30 FPS facial landmark & blink tracker powered by locally bundled
 * MediaPipe Tasks Vision (no runtime CDN dependency).
 *
 * Orientation contract:
 * - Video preview is visually mirrored via CSS (.camera-stream { transform: scaleX(-1); }).
 * - Uploaded JPEG frames are ALWAYS un-mirrored raw camera space (mirrored: false)
 *   for both enrollment and verification so alignment matches identically.
 * - Overlay drawings mirror landmark X (1 - x) to align with the mirrored preview.
 */

let landmarkerPromise = null;

export async function getClientFaceLandmarker() {
    if (landmarkerPromise) return landmarkerPromise;
    const loader = (async () => {
        const mod = await import('/static/vendor/mediapipe/vision_bundle.mjs');
        const vision = await mod.FilesetResolver.forVisionTasks('/static/vendor/mediapipe/wasm');
        return await mod.FaceLandmarker.createFromOptions(vision, {
            baseOptions: {
                modelAssetPath: '/biometric/models/face_landmarker.task',
                delegate: 'GPU'
            },
            runningMode: 'VIDEO',
            outputFaceBlendshapes: true,
            numFaces: 1
        });
    })().catch(async (err) => {
        // Fallback to CPU delegate if WebGL/GPU delegate unavailable
        try {
            const mod = await import('/static/vendor/mediapipe/vision_bundle.mjs');
            const vision = await mod.FilesetResolver.forVisionTasks('/static/vendor/mediapipe/wasm');
            return await mod.FaceLandmarker.createFromOptions(vision, {
                baseOptions: { modelAssetPath: '/biometric/models/face_landmarker.task' },
                runningMode: 'VIDEO',
                outputFaceBlendshapes: true,
                numFaces: 1
            });
        } catch (cpuErr) {
            console.warn('Client MediaPipe Tasks Vision unavailable, falling back to server burst:', err, cpuErr);
            return null;
        }
    });
    const timeoutFallback = new Promise((resolve) => setTimeout(() => resolve(null), 6000));
    landmarkerPromise = Promise.race([loader, timeoutFallback]);
    return landmarkerPromise;
}

function dist2d(a, b) {
    return Math.hypot(a.x - b.x, a.y - b.y);
}

export function analyzeLandmarks(landmarks, blendshapes, width, height) {
    const p33 = landmarks[33], p133 = landmarks[133], p160 = landmarks[160], p144 = landmarks[144], p158 = landmarks[158], p153 = landmarks[153];
    const p362 = landmarks[362], p263 = landmarks[263], p385 = landmarks[385], p380 = landmarks[380], p387 = landmarks[387], p373 = landmarks[373];

    const leftEar = (dist2d(p160, p144) + dist2d(p158, p153)) / (2.0 * Math.max(1e-5, dist2d(p33, p133)));
    const rightEar = (dist2d(p385, p380) + dist2d(p387, p373)) / (2.0 * Math.max(1e-5, dist2d(p362, p263)));
    let avgEar = 0.5 * (leftEar + rightEar);

    let blinkBlend = 0;
    if (blendshapes && blendshapes.categories) {
        for (const c of blendshapes.categories) {
            if (c.categoryName === 'eyeBlinkLeft' || c.categoryName === 'eyeBlinkRight') {
                blinkBlend = Math.max(blinkBlend, c.score || 0);
            }
        }
        if (blinkBlend >= 0.45) {
            avgEar = Math.min(avgEar, 0.14);
        }
    }

    const eyeMidX = 0.5 * (p33.x + p263.x);
    const eyeMidY = 0.5 * (p33.y + p263.y);
    const eyeSpan = Math.max(1e-5, Math.abs(p263.x - p33.x));
    const faceH = Math.max(1e-5, Math.abs(landmarks[152].y - landmarks[10].y));
    const yawDeg = ((landmarks[1].x - eyeMidX) / eyeSpan) * 90.0;
    const pitchDeg = (0.21 - ((landmarks[1].y - eyeMidY) / faceH)) * 130.0;
    const rollDeg = Math.atan2((p263.y - p33.y) * height, (p263.x - p33.x) * width) * (180.0 / Math.PI);

    const lcX = 0.5 * (p33.x + p133.x), lcY = 0.5 * (p33.y + p133.y);
    const rcX = 0.5 * (p362.x + p263.x), rcY = 0.5 * (p362.y + p263.y);
    const interocularRatio = Math.hypot((rcX - lcX) * width, (rcY - lcY) * height) / Math.max(1, width);

    return {
        leftEar,
        rightEar,
        avgEar,
        blinkBlend,
        yawDeg,
        pitchDeg,
        rollDeg,
        interocularRatio,
        eyeMidX,
        eyeMidY,
        leftEyePts: [33, 160, 158, 133, 153, 144].map(i => landmarks[i]),
        rightEyePts: [362, 385, 387, 263, 373, 380].map(i => landmarks[i])
    };
}

export function captureRawJpeg(videoEl, canvasEl, maxW = 480, quality = 0.78) {
    if (!videoEl || !videoEl.videoWidth) return null;
    const scale = videoEl.videoWidth > maxW ? (maxW / videoEl.videoWidth) : 1;
    canvasEl.width = Math.max(1, Math.round(videoEl.videoWidth * scale));
    canvasEl.height = Math.max(1, Math.round(videoEl.videoHeight * scale));
    const ctx = canvasEl.getContext('2d', { willReadFrequently: true });
    ctx.drawImage(videoEl, 0, 0, canvasEl.width, canvasEl.height);

    // Quick luminance check to warn user before sending dark/blown-out frames
    let brightness = 128;
    try {
        const sample = ctx.getImageData(
            Math.floor(canvasEl.width * 0.25),
            Math.floor(canvasEl.height * 0.25),
            Math.max(1, Math.floor(canvasEl.width * 0.5)),
            Math.max(1, Math.floor(canvasEl.height * 0.5))
        ).data;
        let sum = 0;
        let count = 0;
        for (let i = 0; i < sample.length; i += 16) {
            sum += 0.299 * sample[i] + 0.587 * sample[i + 1] + 0.114 * sample[i + 2];
            count++;
        }
        brightness = count > 0 ? sum / count : 128;
    } catch (_) {}

    return {
        dataUrl: canvasEl.toDataURL('image/jpeg', quality),
        brightness
    };
}

export function drawGuideOverlay(overlayCanvas, metrics, mirrorPreview = true, stateColor = '#38bdf8') {
    if (!overlayCanvas) return;
    const w = overlayCanvas.clientWidth || 480;
    const h = overlayCanvas.clientHeight || 360;
    if (overlayCanvas.width !== w || overlayCanvas.height !== h) {
        overlayCanvas.width = w;
        overlayCanvas.height = h;
    }
    const ctx = overlayCanvas.getContext('2d');
    ctx.clearRect(0, 0, w, h);

    // Subtle oval face guide centered in viewport
    ctx.save();
    ctx.strokeStyle = metrics ? stateColor : 'rgba(148, 163, 184, 0.7)';
    ctx.lineWidth = 2;
    ctx.setLineDash([6, 5]);
    ctx.beginPath();
    ctx.ellipse(w / 2, h * 0.48, w * 0.21, h * 0.34, 0, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();

    if (!metrics) return;

    const drawRing = (pts, color) => {
        if (!pts || pts.length === 0) return;
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.8;
        ctx.beginPath();
        pts.forEach((p, idx) => {
            const nx = mirrorPreview ? (1 - p.x) : p.x;
            const px = nx * w;
            const py = p.y * h;
            if (idx === 0) ctx.moveTo(px, py);
            else ctx.lineTo(px, py);
        });
        ctx.closePath();
        ctx.stroke();
    };
    drawRing(metrics.leftEyePts, '#10b981');
    drawRing(metrics.rightEyePts, '#38bdf8');
}

/**
 * Runs 30 FPS liveness challenge capture in browser (1s warm-up, 1s baseline calibration,
 * up to 6s challenge window with live countdown, capturing 8-12 relevant frames + timestamps).
 */
export class LiveChallengeSession {
    constructor({ videoEl, capCanvas, overlayCanvas, challengeType, livenessMode, onStatus, onComplete, onError }) {
        this.videoEl = videoEl;
        this.capCanvas = capCanvas;
        this.overlayCanvas = overlayCanvas;
        this.challengeType = challengeType || 'BLINK_ONCE';
        this.livenessMode = livenessMode || 'strict';
        this.onStatus = onStatus || (() => {});
        this.onComplete = onComplete || (() => {});
        this.onError = onError || (() => {});
        this.stopped = false;
        this.rafId = null;
        this.landmarker = null;
        this.startTs = performance.now();
        this.lastVideoTime = -1;
        this.ringBuffer = [];
        this.calibrationEars = [];
        this.baselineEar = null;
        this.calibStartTs = null;
        this.challengeStartTs = null;
        this.blinksCount = 0;
        this.blinkPhase = 'OPEN';
        this.turnPeakReached = false;
        this.postChallengeFrames = [];
        this.challengeDone = false;
        this.lastCaptureTs = 0;
        this.detectErrors = 0;

        this._onVisChange = () => {
            if (!document.hidden && !this.stopped && !this.rafId) {
                this._tick();
            }
        };
        document.addEventListener('visibilitychange', this._onVisChange);
    }

    stop() {
        this.stopped = true;
        if (this.rafId) {
            cancelAnimationFrame(this.rafId);
            this.rafId = null;
        }
        document.removeEventListener('visibilitychange', this._onVisChange);
    }

    async start() {
        this.landmarker = await getClientFaceLandmarker();
        if (this.stopped) return;
        this.startTs = performance.now();
        if (!this.landmarker) {
            // Fallback burst loop if WASM unavailable
            await this._fallbackBurst();
            return;
        }
        this._tick();
    }

    async _fallbackBurst() {
        this.onStatus({ phase: 'FALLBACK', message: 'Warming up camera, then capturing blink burst...', countdown: 4 });
        await new Promise(r => setTimeout(r, 1000));
        const frames = [];
        const timestamps = [];
        for (let i = 0; i < 10; i++) {
            if (this.stopped) return;
            while (document.hidden && !this.stopped) {
                await new Promise(r => setTimeout(r, 150));
            }
            const cap = captureRawJpeg(this.videoEl, this.capCanvas, 480, 0.78);
            if (cap) {
                frames.push(cap.dataUrl);
                timestamps.push(Date.now());
            }
            this.onStatus({
                phase: 'CHALLENGE',
                message: `Perform prompt now (${Math.max(1, 3 - Math.floor(i / 3))}s)...`,
                countdown: Math.max(1, 3 - Math.floor(i / 3))
            });
            await new Promise(r => setTimeout(r, 240));
        }
        if (!this.stopped) {
            this.stop();
            this.onComplete({ frames, timestamps, burst: true, mirrored: false });
        }
    }

    _tick() {
        if (this.stopped) return;
        if (document.hidden) {
            this.rafId = null;
            this.onStatus({ phase: 'PAUSED', message: 'Tab hidden — camera verification paused.' });
            return;
        }

        const now = performance.now();
        const elapsedWarmup = now - this.startTs;

        if (this.videoEl.readyState >= 2 && this.videoEl.currentTime !== this.lastVideoTime) {
            this.lastVideoTime = this.videoEl.currentTime;
            let res = null;
            try {
                res = this.landmarker.detectForVideo(this.videoEl, now);
                this.detectErrors = 0;
            } catch (_) {
                res = null;
                this.detectErrors++;
                if (this.detectErrors >= 5) {
                    this.rafId = null;
                    this._fallbackBurst();
                    return;
                }
            }

            if (elapsedWarmup < 1000) {
                drawGuideOverlay(this.overlayCanvas, null, true, '#94a3b8');
                this.onStatus({ phase: 'WARMUP', message: 'Warming up camera (auto-exposure)...', lighting: 'Settling', distance: 'Checking' });
                this.rafId = requestAnimationFrame(() => this._tick());
                return;
            }

            if (!res || !res.faceLandmarks || res.faceLandmarks.length === 0) {
                drawGuideOverlay(this.overlayCanvas, null, true, '#f59e0b');
                this.onStatus({ phase: 'NO_FACE', message: 'No face found — center your face inside the oval guide.', lighting: 'Unknown', distance: 'No Face' });
                this.rafId = requestAnimationFrame(() => this._tick());
                return;
            }

            const metrics = analyzeLandmarks(
                res.faceLandmarks[0],
                res.faceBlendshapes && res.faceBlendshapes[0],
                this.videoEl.videoWidth || 640,
                this.videoEl.videoHeight || 480
            );

            // Distance check
            let distanceLabel = 'OK';
            let guidance = null;
            if (metrics.interocularRatio < 0.13) {
                distanceLabel = 'Too Far';
                guidance = 'Move closer to the camera.';
            } else if (metrics.interocularRatio > 0.44) {
                distanceLabel = 'Too Close';
                guidance = 'Move slightly farther from the camera.';
            }

            const poseOk = Math.abs(metrics.yawDeg) <= 16 && Math.abs(metrics.pitchDeg) <= 20;
            const ringColor = guidance ? '#f59e0b' : (this.challengeDone ? '#10b981' : '#38bdf8');
            drawGuideOverlay(this.overlayCanvas, metrics, true, ringColor);

            // Record full-window compact frames (~16 FPS, 384px JPEG 0.70, up to 30 frames) without subsampling
            const eyeEar = Math.min(metrics.leftEar, metrics.rightEar);
            let capObj = null;
            if (now - this.lastCaptureTs >= 60) {
                capObj = captureRawJpeg(this.videoEl, this.capCanvas, 384, 0.70);
                this.lastCaptureTs = now;
                if (capObj) {
                    if (capObj.brightness < 30) guidance = guidance || 'Too dark — add light facing your face.';
                    else if (capObj.brightness > 230) guidance = guidance || 'Overexposed — reduce bright glare behind you.';
                    this.ringBuffer.push({
                        frame: capObj.dataUrl,
                        ts: Date.now(),
                        ear: eyeEar,
                        blinkBlend: metrics.blinkBlend,
                        yaw: metrics.yawDeg,
                        frontalOpen: poseOk && eyeEar >= (this.baselineEar || 0.22) * 0.85
                    });
                    if (this.ringBuffer.length > 30) this.ringBuffer.shift();
                }
            }

            if (guidance) {
                this.onStatus({
                    phase: 'GUIDE',
                    message: guidance,
                    ear: eyeEar,
                    baselineEar: this.baselineEar,
                    blinkDetected: this.blinksCount > 0,
                    distance: distanceLabel,
                    lighting: capObj ? (capObj.brightness < 30 ? 'Too Dark' : capObj.brightness > 230 ? 'Glare' : 'OK') : 'OK'
                });
                this.rafId = requestAnimationFrame(() => this._tick());
                return;
            }

            // Phase 1: ~0.9s open-eye calibration
            if (this.baselineEar === null) {
                if (!this.calibStartTs) this.calibStartTs = now;
                if (!poseOk) {
                    this.onStatus({
                        phase: 'CALIBRATE',
                        message: 'Face found — look straight and keep eyes open for a second.',
                        ear: eyeEar,
                        baselineEar: null,
                        distance: distanceLabel,
                        lighting: 'OK'
                    });
                    this.rafId = requestAnimationFrame(() => this._tick());
                    return;
                }
                if (metrics.blinkBlend < 0.30 && eyeEar > 0.13) {
                    this.calibrationEars.push(eyeEar);
                }
                if (now - this.calibStartTs >= 900 && this.calibrationEars.length >= 6) {
                    const sorted = [...this.calibrationEars].sort((a, b) => a - b);
                    this.baselineEar = Math.max(0.14, Math.min(0.45, sorted[Math.floor(sorted.length * 0.5)]));
                    this.challengeStartTs = now;
                    if (this.livenessMode === 'off') {
                        this.challengeDone = true;
                    }
                } else {
                    this.onStatus({
                        phase: 'CALIBRATE',
                        message: 'Face found — keep eyes open for a second...',
                        ear: eyeEar,
                        baselineEar: null,
                        distance: distanceLabel,
                        lighting: 'OK'
                    });
                    this.rafId = requestAnimationFrame(() => this._tick());
                    return;
                }
            }

            // Phase 2: 6s active challenge window
            const windowSec = 6.0;
            const elapsedChall = (now - this.challengeStartTs) / 1000.0;
            const remaining = Math.max(0, Math.ceil(windowSec - elapsedChall));

            if (!this.challengeDone) {
                if (this.challengeType === 'BLINK_ONCE' || this.challengeType === 'BLINK_TWICE') {
                    const targetBlinks = this.challengeType === 'BLINK_TWICE' ? 2 : 1;
                    const drop = this.baselineEar * 0.82;
                    const rec = this.baselineEar * 0.85;
                    const closedNow = eyeEar < drop || metrics.blinkBlend >= 0.50;
                    const openNow = eyeEar >= rec && metrics.blinkBlend < 0.30;

                    if (this.blinkPhase === 'OPEN' && closedNow) {
                        this.blinkPhase = 'CLOSED';
                    } else if (this.blinkPhase === 'CLOSED' && openNow) {
                        this.blinksCount++;
                        this.blinkPhase = 'OPEN';
                        if (this.blinksCount >= targetBlinks) {
                            this.challengeDone = true;
                        }
                    }
                    const blinkJustDetected = this.blinkPhase === 'CLOSED' || this.blinksCount > 0;
                    const hint = blinkJustDetected
                        ? `Blink detected! (${this.blinksCount}/${targetBlinks})`
                        : (this.challengeType === 'BLINK_TWICE'
                            ? `Blink naturally twice (${this.blinksCount}/2)`
                            : 'Now blink naturally once');
                    this.onStatus({
                        phase: 'CHALLENGE',
                        message: `${hint} (${remaining}s left)`,
                        countdown: remaining,
                        ear: eyeEar,
                        baselineEar: this.baselineEar,
                        blinkDetected: blinkJustDetected,
                        distance: distanceLabel,
                        lighting: 'OK'
                    });
                } else if (this.challengeType === 'TURN_LEFT') {
                    if (metrics.yawDeg >= 11) this.turnPeakReached = true;
                    if (this.turnPeakReached && Math.abs(metrics.yawDeg) <= 13 && eyeEar >= this.baselineEar * 0.85) {
                        this.challengeDone = true;
                    }
                    const hint = this.turnPeakReached
                        ? 'Turn detected — look straight at the camera'
                        : 'Turn your head slightly left, then look straight';
                    this.onStatus({ phase: 'CHALLENGE', message: `${hint} (${remaining}s left)`, countdown: remaining, ear: eyeEar, baselineEar: this.baselineEar, distance: distanceLabel, lighting: 'OK' });
                } else if (this.challengeType === 'TURN_RIGHT') {
                    if (metrics.yawDeg <= -11) this.turnPeakReached = true;
                    if (this.turnPeakReached && Math.abs(metrics.yawDeg) <= 13 && eyeEar >= this.baselineEar * 0.85) {
                        this.challengeDone = true;
                    }
                    const hint = this.turnPeakReached
                        ? 'Turn detected — look straight at the camera'
                        : 'Turn your head slightly right, then look straight';
                    this.onStatus({ phase: 'CHALLENGE', message: `${hint} (${remaining}s left)`, countdown: remaining, ear: eyeEar, baselineEar: this.baselineEar, distance: distanceLabel, lighting: 'OK' });
                }

                if (!this.challengeDone && elapsedChall >= windowSec) {
                    if (this.ringBuffer.length >= 6) {
                        const fullSet = this.ringBuffer.slice(-30);
                        this.stop();
                        this.onComplete({
                            frames: fullSet.map(x => x.frame),
                            timestamps: fullSet.map(x => x.ts),
                            client_trace: fullSet.map(x => ({ ts: x.ts, ear: Number(x.ear.toFixed(4)), blink_blend: Number((x.blinkBlend || 0).toFixed(4)) })),
                            burst: true,
                            mirrored: false
                        });
                        return;
                    }
                    this.stop();
                    this.onError('Not blinking or no face detected in 6s window. Click Retry and blink naturally.');
                    return;
                }
            } else {
                // Collect crisp open frontal recovery frames, then upload FULL window (no subsampling!)
                this.onStatus({
                    phase: 'SETTLING',
                    message: this.livenessMode === 'off' ? 'Capturing open frontal frames...' : 'Blink detected! Hold steady looking straight...',
                    ear: eyeEar,
                    baselineEar: this.baselineEar,
                    blinkDetected: this.blinksCount > 0,
                    distance: distanceLabel,
                    lighting: 'OK'
                });
                if (capObj && poseOk && eyeEar >= this.baselineEar * 0.85) {
                    this.postChallengeFrames.push({ frame: capObj.dataUrl, ts: Date.now(), ear: eyeEar, blinkBlend: metrics.blinkBlend });
                }
                if (this.postChallengeFrames.length >= 6 || ((now - this.challengeStartTs) / 1000.0 > windowSec + 1.2 && this.postChallengeFrames.length >= 3)) {
                    const combined = this.ringBuffer.slice(-30);
                    this.stop();
                    this.onComplete({
                        frames: combined.map(x => x.frame),
                        timestamps: combined.map(x => x.ts),
                        client_trace: combined.map(x => ({ ts: x.ts, ear: Number(x.ear.toFixed(4)), blink_blend: Number((x.blinkBlend || 0).toFixed(4)) })),
                        burst: true,
                        mirrored: false
                    });
                    return;
                }
            }
        }
        this.rafId = requestAnimationFrame(() => this._tick());
    }
}
