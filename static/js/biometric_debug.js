document.addEventListener('DOMContentLoaded', () => {
    const video = document.getElementById('dbgVideo');
    const overlay = document.getElementById('dbgOverlayCanvas');
    const capCanvas = document.getElementById('dbgCaptureCanvas');
    const startBtn = document.getElementById('dbgStartBtn');
    const resetBtn = document.getElementById('dbgResetBtn');
    const stopBtn = document.getElementById('dbgStopBtn');
    const methodBadge = document.getElementById('dbgMethodBadge');
    const statusPrompt = document.getElementById('dbgStatusPrompt');

    const elFace = document.getElementById('dbgFaceFound');
    const elFps = document.getElementById('dbgFps');
    const elEar = document.getElementById('dbgPerEyeEar');
    const elBase = document.getElementById('dbgBaselineState');
    const elQual = document.getElementById('dbgQuality');
    const elPose = document.getElementById('dbgPose');
    const elMir = document.getElementById('dbgMirror');
    const elSim = document.getElementById('dbgSim');

    let stream = null;
    let running = false;
    let resetNext = false;

    function drawLandmarks(leftPts, rightPts, mirrorPreview) {
        if (!overlay || !video.videoWidth) return;
        overlay.width = overlay.clientWidth || 480;
        overlay.height = overlay.clientHeight || 360;
        const ctx = overlay.getContext('2d');
        ctx.clearRect(0, 0, overlay.width, overlay.height);
        const drawEye = (pts, color) => {
            if (!pts || pts.length === 0) return;
            ctx.strokeStyle = color;
            ctx.fillStyle = color;
            ctx.lineWidth = 2;
            ctx.beginPath();
            pts.forEach((p, idx) => {
                const nx = mirrorPreview ? (1 - p[0]) : p[0];
                const x = nx * overlay.width;
                const y = p[1] * overlay.height;
                if (idx === 0) ctx.moveTo(x, y);
                else ctx.lineTo(x, y);
                ctx.fillRect(x - 2, y - 2, 4, 4);
            });
            ctx.closePath();
            ctx.stroke();
        };
        drawEye(leftPts, '#10b981');
        drawEye(rightPts, '#38bdf8');
    }

    async function loop() {
        if (!running) return;
        if (video.videoWidth) {
            const maxW = 480;
            const scale = video.videoWidth > maxW ? (maxW / video.videoWidth) : 1;
            capCanvas.width = Math.round(video.videoWidth * scale);
            capCanvas.height = Math.round(video.videoHeight * scale);
            capCanvas.getContext('2d').drawImage(video, 0, 0, capCanvas.width, capCanvas.height);
            const frame = capCanvas.toDataURL('image/jpeg', 0.72);
            const t0 = performance.now();
            try {
                const res = await fetch('/api/receiver/debug/inspect', {
                    method: 'POST',
                    headers: window.csrfHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({ frame, reset: resetNext })
                });
                resetNext = false;
                const d = await window.parseJsonResponse(res);
                const rtt = Math.round(performance.now() - t0);
                elFace.textContent = d.face_found ? `Yes (${d.method})` : `No (${d.quality_message || 'None'})`;
                elFps.textContent = `${d.fps} FPS | ${d.latency_ms}ms srv / ${rtt}ms RTT`;
                elQual.textContent = `B=${d.brightness} / Lap=${d.sharpness} (${d.quality_ok ? 'OK' : d.quality_message})`;
                elMir.textContent = `Preview=${d.mirror_preview ? 'Mirrored' : 'Raw'} / Upload=${d.uploaded_mirrored ? 'Mirrored' : 'Raw'} (${(d.frame_size || []).join('x')})`;
                methodBadge.textContent = d.face_found ? d.method : 'Quality/Face Miss';
                if (d.face_found) {
                    elEar.textContent = `L=${d.left_ear} / R=${d.right_ear} (Avg=${d.avg_ear})`;
                    elBase.textContent = `${d.ear_baseline} / ${d.blink_state}${d.liveness_passed ? ' (PASSED)' : ''}`;
                    const p = d.head_pose || {};
                    elPose.textContent = `Yaw=${p.yaw_deg}° Pitch=${p.pitch_deg}° Roll=${p.roll_deg}°`;
                    elSim.textContent = d.similarity !== null && d.similarity !== undefined ? `${(d.similarity * 100).toFixed(2)}% (thresh ${(d.threshold * 100).toFixed(1)}%)` : 'Not enrolled yet';
                    drawLandmarks(d.left_eye_pts, d.right_eye_pts, d.mirror_preview);
                    statusPrompt.textContent = `State: ${d.blink_state} | EAR: ${d.avg_ear} / Base: ${d.ear_baseline}`;
                } else {
                    drawLandmarks([], [], true);
                    statusPrompt.textContent = d.quality_message || 'No face detected';
                }
            } catch (e) {
                statusPrompt.textContent = e.message;
            }
        }
        if (running) setTimeout(loop, 40);
    }

    startBtn.addEventListener('click', async () => {
        try {
            stream = await navigator.mediaDevices.getUserMedia({ video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' } });
            video.srcObject = stream;
            running = true;
            startBtn.disabled = true;
            stopBtn.disabled = false;
            loop();
        } catch (err) {
            statusPrompt.textContent = `Camera error: ${err.message}`;
        }
    });
    resetBtn.addEventListener('click', () => { resetNext = true; });
    stopBtn.addEventListener('click', () => {
        running = false;
        if (stream) { stream.getTracks().forEach(t => t.stop()); stream = null; }
        startBtn.disabled = false;
        stopBtn.disabled = true;
    });
});
