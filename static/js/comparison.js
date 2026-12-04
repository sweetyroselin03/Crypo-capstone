document.addEventListener('DOMContentLoaded', () => {
    const runBenchmarkBtn = document.getElementById('runBenchmarkBtn');
    const benchmarkTableBody = document.getElementById('benchmarkTableBody');
    const benchmarkAlert = document.getElementById('benchmarkAlert');

    let latencyChart = null;
    let throughputChart = null;
    let lastBenchmarkPayload = null;

    const ICONS = {
        play: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><polygon points="5 3 19 12 5 21 5 3"/></svg>',
        spinner: '<svg class="icon icon-sm icon-spin" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>',
        check: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>'
    };

    function getThemeTokens() {
        const cs = getComputedStyle(document.documentElement);
        const read = (name, fallback) => (cs.getPropertyValue(name) || '').trim() || fallback;
        return {
            text: read('--color-text', '#0f172a'),
            muted: read('--color-text-muted', '#475569'),
            grid: read('--chart-grid', 'rgba(15, 23, 42, 0.08)'),
            aesBg: read('--chart-aes-bg', 'rgba(15, 76, 129, 0.78)'),
            aesBorder: read('--chart-aes-border', '#0f4c81'),
            bfBg: read('--chart-bf-bg', 'rgba(180, 83, 9, 0.78)'),
            bfBorder: read('--chart-bf-border', '#b45309'),
            aesLine: read('--chart-aes-line', '#15803d'),
            aesFill: read('--chart-aes-fill', 'rgba(21, 128, 61, 0.14)'),
            bfLine: read('--chart-bf-line', '#b45309'),
            bfFill: read('--chart-bf-fill', 'rgba(180, 83, 9, 0.12)')
        };
    }

    function showBenchmarkAlert(msg, type) {
        if (!benchmarkAlert) return;
        benchmarkAlert.className = `alert-box alert-${type || 'danger'}`;
        benchmarkAlert.textContent = msg;
        benchmarkAlert.style.display = 'flex';
    }

    function initCharts(labels, aesLatencies, bfLatencies, aesThroughputs, bfThroughputs) {
        if (typeof Chart === 'undefined') {
            showBenchmarkAlert('Chart.js library unavailable; displaying tabular results below.', 'warning');
            return;
        }

        const tokens = getThemeTokens();
        const ctxLat = document.getElementById('latencyChart').getContext('2d');
        const ctxThr = document.getElementById('throughputChart').getContext('2d');

        if (latencyChart) latencyChart.destroy();
        if (throughputChart) throughputChart.destroy();

        latencyChart = new Chart(ctxLat, {
            type: 'bar',
            data: {
                labels: labels,
                datasets: [
                    {
                        label: 'AES-128-CBC (ms)',
                        data: aesLatencies,
                        backgroundColor: tokens.aesBg,
                        borderColor: tokens.aesBorder,
                        borderWidth: 1.5
                    },
                    {
                        label: 'Blowfish-CBC (ms)',
                        data: bfLatencies,
                        backgroundColor: tokens.bfBg,
                        borderColor: tokens.bfBorder,
                        borderWidth: 1.5
                    }
                ]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    y: {
                        beginAtZero: true,
                        ticks: { color: tokens.muted },
                        title: { display: true, text: 'Latency (ms)', color: tokens.muted },
                        grid: { color: tokens.grid }
                    },
                    x: {
                        ticks: { color: tokens.muted },
                        title: { display: true, text: 'Payload Size', color: tokens.muted },
                        grid: { color: tokens.grid }
                    }
                },
                plugins: {
                    legend: { labels: { color: tokens.text } }
                }
            }
        });

        throughputChart = new Chart(ctxThr, {
            type: 'line',
            data: {
                labels: labels,
                datasets: [
                    {
                        label: 'AES-128-CBC (KB/s)',
                        data: aesThroughputs,
                        borderColor: tokens.aesLine,
                        backgroundColor: tokens.aesFill,
                        fill: true,
                        tension: 0.25
                    },
                    {
                        label: 'Blowfish-CBC (KB/s)',
                        data: bfThroughputs,
                        borderColor: tokens.bfLine,
                        backgroundColor: tokens.bfFill,
                        fill: true,
                        tension: 0.25
                    }
                ]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    y: {
                        beginAtZero: true,
                        ticks: { color: tokens.muted },
                        title: { display: true, text: 'Throughput (KB/s)', color: tokens.muted },
                        grid: { color: tokens.grid }
                    },
                    x: {
                        ticks: { color: tokens.muted },
                        title: { display: true, text: 'Payload Size', color: tokens.muted },
                        grid: { color: tokens.grid }
                    }
                },
                plugins: {
                    legend: { labels: { color: tokens.text } }
                }
            }
        });
    }

    // Re-read token colors live when theme switches
    window.addEventListener('themechange', () => {
        if (lastBenchmarkPayload) {
            const { labels, aesLatencies, bfLatencies, aesThroughputs, bfThroughputs } = lastBenchmarkPayload;
            initCharts(labels, aesLatencies, bfLatencies, aesThroughputs, bfThroughputs);
        }
    });

    async function runBenchmark() {
        runBenchmarkBtn.disabled = true;
        runBenchmarkBtn.innerHTML = ICONS.spinner + '<span>Running Benchmark...</span>';
        benchmarkTableBody.innerHTML = '<tr><td colspan="6" class="text-center text-muted">Executing cipher benchmark tests...</td></tr>';
        if (benchmarkAlert) benchmarkAlert.style.display = 'none';

        try {
            const res = await fetch('/api/benchmark/run');
            const data = await window.parseJsonResponse(res);

            if (!data.success) {
                showBenchmarkAlert('Benchmark failed: ' + (data.error || 'Unknown error'), 'danger');
                return;
            }

            const items = data.benchmark_data;
            const labels = items.map(i => `${i.size_kb} KB`);
            const aesLatencies = items.map(i => i.aes_time_ms);
            const bfLatencies = items.map(i => i.blowfish_time_ms);
            const aesThroughputs = items.map(i => i.aes_throughput_kb_s);
            const bfThroughputs = items.map(i => i.blowfish_throughput_kb_s);

            lastBenchmarkPayload = { labels, aesLatencies, bfLatencies, aesThroughputs, bfThroughputs };

            benchmarkTableBody.innerHTML = items.map(i => {
                const aesWins = i.aes_throughput_kb_s >= i.blowfish_throughput_kb_s;
                const winner = aesWins
                    ? `<span class="badge badge-success">${ICONS.check} AES-128</span>`
                    : `<span class="badge badge-warning">${ICONS.check} Blowfish</span>`;

                return `
                    <tr>
                        <td><strong>${i.size_kb} KB</strong></td>
                        <td class="mono">${i.aes_time_ms} ms</td>
                        <td class="mono">${i.blowfish_time_ms} ms</td>
                        <td class="mono text-success">${i.aes_throughput_kb_s.toLocaleString()} KB/s</td>
                        <td class="mono text-warning">${i.blowfish_throughput_kb_s.toLocaleString()} KB/s</td>
                        <td>${winner}</td>
                    </tr>
                `;
            }).join('');

            initCharts(labels, aesLatencies, bfLatencies, aesThroughputs, bfThroughputs);
        } catch (err) {
            showBenchmarkAlert('Benchmark request failed: ' + err.message, 'danger');
        } finally {
            runBenchmarkBtn.disabled = false;
            runBenchmarkBtn.innerHTML = ICONS.play + '<span>Run Benchmark</span>';
        }
    }

    runBenchmarkBtn.addEventListener('click', runBenchmark);
    runBenchmark();
});
