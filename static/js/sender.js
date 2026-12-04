document.addEventListener('DOMContentLoaded', () => {
    const senderForm = document.getElementById('senderForm');
    const senderLayout = document.getElementById('senderLayout');
    const senderAlert = document.getElementById('senderAlert');
    const receiverSearchInput = document.getElementById('receiverSearchInput');
    const recipientSelect = document.getElementById('recipientSelect');
    const uploadFile = document.getElementById('uploadFile');
    const fileLabel = document.getElementById('fileLabel');
    const dropArea = document.getElementById('dropArea');
    const loadSampleBtn = document.getElementById('loadSampleBtn');
    const togglePwdBtn = document.getElementById('togglePwdBtn');
    const transferPassword = document.getElementById('transferPassword');
    const pwdStrengthBar = document.getElementById('pwdStrengthBar');
    const pwdStrengthLabel = document.getElementById('pwdStrengthLabel');
    const encryptBtn = document.getElementById('encryptBtn');

    const resultCard = document.getElementById('resultCard');
    const qrImage = document.getElementById('qrImage');
    const resTransferId = document.getElementById('resTransferId');
    const resSize = document.getElementById('resSize');
    const resTime = document.getElementById('resTime');
    const resThroughput = document.getElementById('resThroughput');
    const downloadQrLink = document.getElementById('downloadQrLink');
    const downloadEncLink = document.getElementById('downloadEncLink');
    const cipherBadge = document.getElementById('cipherBadge');

    const ICONS = {
        eye: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>',
        eyeOff: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>',
        lock: '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>',
        spinner: '<svg class="icon icon-spin" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>',
        check: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>',
        sample: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><line x1="9" y1="15" x2="15" y2="15"/></svg>',
        alert: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>'
    };

    function showSenderAlert(message, type) {
        if (!senderAlert) return;
        senderAlert.className = 'alert-box alert-' + (type || 'danger');
        senderAlert.innerHTML = (type === 'success' ? ICONS.check : ICONS.alert) + '<span></span>';
        senderAlert.querySelector('span').textContent = message;
        senderAlert.style.display = 'flex';
    }

    function hideSenderAlert() {
        if (senderAlert) senderAlert.style.display = 'none';
    }

    function setSelectedFileText(file) {
        fileLabel.innerHTML = '';
        const prefix = document.createTextNode('Selected: ');
        const strong = document.createElement('strong');
        strong.textContent = file.name;
        const sizeText = document.createTextNode(` (${(file.size / 1024).toFixed(1)} KB)`);
        fileLabel.append(prefix, strong, sizeText);
    }

    function updatePasswordStrength(pwd) {
        if (!pwdStrengthBar || !pwdStrengthLabel) return;
        if (!pwd) {
            pwdStrengthBar.setAttribute('data-level', '');
            pwdStrengthLabel.textContent = 'Password strength: enter at least 6 characters';
            return;
        }
        let score = 0;
        if (pwd.length >= 6) score++;
        if (pwd.length >= 10) score++;
        if (/[A-Z]/.test(pwd) && /[a-z]/.test(pwd)) score++;
        if (/[0-9]/.test(pwd)) score++;
        if (/[^A-Za-z0-9]/.test(pwd)) score++;

        if (pwd.length < 6 || score <= 1) {
            pwdStrengthBar.setAttribute('data-level', 'weak');
            pwdStrengthLabel.textContent = 'Password strength: Weak (minimum 6 characters)';
        } else if (score === 2) {
            pwdStrengthBar.setAttribute('data-level', 'fair');
            pwdStrengthLabel.textContent = 'Password strength: Fair (add symbols or numbers)';
        } else if (score === 3 || score === 4) {
            pwdStrengthBar.setAttribute('data-level', 'good');
            pwdStrengthLabel.textContent = 'Password strength: Good';
        } else {
            pwdStrengthBar.setAttribute('data-level', 'strong');
            pwdStrengthLabel.textContent = 'Password strength: Strong';
        }
    }

    // Live search of registered receivers (enrolled selectable; pending clearly labeled)
    const receiverSearchResults = document.getElementById('receiverSearchResults');
    let searchTimer = null;

    function renderReceiverMatches(receivers, queryText) {
        if (!receiverSearchResults) return;
        if (!queryText) {
            receiverSearchResults.style.display = 'none';
            receiverSearchResults.innerHTML = '';
            return;
        }
        receiverSearchResults.innerHTML = '';
        receiverSearchResults.style.display = 'flex';
        if (receivers.length === 0) {
            const empty = document.createElement('span');
            empty.className = 'text-muted';
            empty.style.fontSize = 'var(--text-xs)';
            empty.textContent = `No registered receiver matching "${queryText}".`;
            receiverSearchResults.appendChild(empty);
            return;
        }
        receivers.forEach(r => {
            if (r.enrolled) {
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'btn btn-sm btn-outline receiver-match-chip';
                btn.textContent = `${r.username} (${r.email}) — Enrolled`;
                btn.addEventListener('click', () => {
                    recipientSelect.value = String(r.id);
                    showSenderAlert(`Selected receiver: ${r.username}`, 'info');
                });
                receiverSearchResults.appendChild(btn);
            } else {
                const span = document.createElement('span');
                span.className = 'badge badge-warning';
                span.textContent = `${r.username} (${r.email}) — Eye Enrollment Pending`;
                receiverSearchResults.appendChild(span);
            }
        });
    }

    if (receiverSearchInput && recipientSelect) {
        receiverSearchInput.addEventListener('input', () => {
            clearTimeout(searchTimer);
            searchTimer = setTimeout(async () => {
                const rawQuery = receiverSearchInput.value.trim();
                const q = encodeURIComponent(rawQuery);
                try {
                    const res = await fetch(`/api/sender/receivers?q=${q}`);
                    const data = await window.parseJsonResponse(res);
                    if (!data.success) return;
                    const prevVal = recipientSelect.value;
                    recipientSelect.innerHTML = '';
                    if (data.receivers.length === 0) {
                        const opt = document.createElement('option');
                        opt.value = '';
                        opt.textContent = 'No matching registered receivers found';
                        recipientSelect.appendChild(opt);
                    } else {
                        const placeholder = document.createElement('option');
                        placeholder.value = '';
                        placeholder.textContent = '-- Choose an enrolled receiver --';
                        recipientSelect.appendChild(placeholder);
                        const enrolledList = [];
                        data.receivers.forEach(r => {
                            const opt = document.createElement('option');
                            if (r.enrolled) {
                                opt.value = String(r.id);
                                opt.textContent = `${r.username} (${r.email})`;
                                if (String(r.id) === prevVal) opt.selected = true;
                                enrolledList.push(r);
                            } else {
                                opt.value = '';
                                opt.disabled = true;
                                opt.textContent = `${r.username} (${r.email}) — Eye Enrollment Pending`;
                            }
                            recipientSelect.appendChild(opt);
                        });
                        if (enrolledList.length === 1 && !recipientSelect.value) {
                            recipientSelect.value = String(enrolledList[0].id);
                        }
                    }
                    renderReceiverMatches(data.receivers, rawQuery);
                } catch (err) {
                    // Preserve existing options silently on transient search error
                }
            }, 200);
        });
    }

    togglePwdBtn.addEventListener('click', () => {
        const isHidden = transferPassword.type === 'password';
        transferPassword.type = isHidden ? 'text' : 'password';
        togglePwdBtn.innerHTML = isHidden ? ICONS.eyeOff : ICONS.eye;
        togglePwdBtn.setAttribute('aria-pressed', isHidden ? 'true' : 'false');
        togglePwdBtn.setAttribute('aria-label', isHidden ? 'Hide password' : 'Show password');
    });

    transferPassword.addEventListener('input', () => {
        updatePasswordStrength(transferPassword.value);
    });

    const radioCards = document.querySelectorAll('.radio-card');
    radioCards.forEach(card => {
        const radio = card.querySelector('input[type="radio"]');
        if (radio) {
            radio.addEventListener('change', () => {
                radioCards.forEach(c => c.classList.remove('selected'));
                if (radio.checked) card.classList.add('selected');
            });
        }
    });

    uploadFile.addEventListener('change', () => {
        hideSenderAlert();
        if (uploadFile.files.length > 0) {
            setSelectedFileText(uploadFile.files[0]);
        }
    });

    ['dragenter', 'dragover'].forEach(eventName => {
        dropArea.addEventListener(eventName, (e) => {
            e.preventDefault();
            e.stopPropagation();
            dropArea.classList.add('dragover');
        });
    });

    ['dragleave', 'drop'].forEach(eventName => {
        dropArea.addEventListener(eventName, (e) => {
            e.preventDefault();
            e.stopPropagation();
            dropArea.classList.remove('dragover');
        });
    });

    dropArea.addEventListener('drop', (e) => {
        const dt = e.dataTransfer;
        if (dt && dt.files.length > 0) {
            uploadFile.files = dt.files;
            setSelectedFileText(dt.files[0]);
            hideSenderAlert();
        }
    });

    loadSampleBtn.addEventListener('click', async () => {
        hideSenderAlert();
        try {
            loadSampleBtn.disabled = true;
            loadSampleBtn.innerHTML = ICONS.spinner + '<span>Loading...</span>';
            const response = await fetch('/data/sample_contract.xlsx');
            if (!response.ok) {
                throw new Error('Could not fetch sample_contract.xlsx');
            }
            const blob = await response.blob();
            const file = new File([blob], 'sample_contract.xlsx', {
                type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            });
            const dataTransfer = new DataTransfer();
            dataTransfer.items.add(file);
            uploadFile.files = dataTransfer.files;

            setSelectedFileText(file);
            transferPassword.value = 'CapstoneSecret#2026';
            updatePasswordStrength(transferPassword.value);
            loadSampleBtn.innerHTML = ICONS.check + '<span>Sample Loaded</span>';
            if (window.showToast) window.showToast('Sample contract loaded.', 'success');
        } catch (err) {
            showSenderAlert(`Failed to load sample contract: ${err.message}`, 'danger');
        } finally {
            setTimeout(() => {
                loadSampleBtn.disabled = false;
                loadSampleBtn.innerHTML = ICONS.sample + '<span>Load Sample Contract (.xlsx)</span>';
            }, 2200);
        }
    });

    senderForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        hideSenderAlert();

        if (!recipientSelect.value) {
            showSenderAlert('Please select an eye-enrolled receiver first.', 'danger');
            return;
        }
        if (!uploadFile.files.length) {
            showSenderAlert('Please select a file to encrypt.', 'danger');
            return;
        }

        encryptBtn.disabled = true;
        encryptBtn.innerHTML = ICONS.spinner + '<span>Encrypting &amp; Wrapping Key...</span>';

        const formData = new FormData(senderForm);

        try {
            const response = await fetch('/sender/upload', {
                method: 'POST',
                headers: window.csrfHeaders(),
                body: formData
            });

            const data = await window.parseJsonResponse(response);

            if (!data.success) {
                showSenderAlert(`Encryption failed: ${data.error}`, 'danger');
                return;
            }

            resTransferId.textContent = data.transfer_id;
            resSize.textContent = `${data.size_kb} KB`;
            resTime.textContent = `${data.enc_time_ms} ms`;
            resThroughput.textContent = `${data.throughput_kb_s} KB/s`;
            cipherBadge.textContent = `${data.cipher}-CBC`;

            qrImage.src = data.qr_image_url;
            downloadQrLink.href = data.qr_image_url;
            downloadQrLink.download = `QR_${data.transfer_id}.png`;

            downloadEncLink.href = data.encrypted_file_url;
            downloadEncLink.download = `${data.transfer_id}.enc`;

            resultCard.style.display = 'block';
            if (senderLayout) senderLayout.classList.add('has-result');
            showSenderAlert('File encrypted and delivered to the receiver inbox.', 'success');
            if (window.showToast) window.showToast(`Transfer ${data.transfer_id} sent.`, 'success');
            resultCard.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        } catch (err) {
            showSenderAlert(`Network or Server error: ${err.message}`, 'danger');
        } finally {
            encryptBtn.disabled = false;
            encryptBtn.innerHTML = ICONS.lock + '<span>Encrypt File &amp; Send to Receiver</span>';
        }
    });
});
