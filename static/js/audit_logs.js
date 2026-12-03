document.addEventListener('DOMContentLoaded', () => {
    const searchInput = document.getElementById('auditSearchInput');
    const filterButtons = document.querySelectorAll('[data-status-filter]');
    const countBadge = document.getElementById('auditCountBadge');
    const noMatchRow = document.getElementById('noFilterMatchRow');
    const rows = Array.from(document.querySelectorAll('#auditLogsBody tr[data-status]'));

    let currentStatus = 'ALL';

    function applyFilters() {
        const query = (searchInput ? searchInput.value : '').trim().toLowerCase();
        let visibleCount = 0;

        rows.forEach(row => {
            const status = row.getAttribute('data-status');
            const haystack = row.getAttribute('data-search') || '';
            const matchesStatus = currentStatus === 'ALL' || status === currentStatus;
            const matchesQuery = !query || haystack.includes(query);
            const show = matchesStatus && matchesQuery;
            row.style.display = show ? '' : 'none';
            if (show) visibleCount++;
        });

        if (noMatchRow && rows.length > 0) {
            noMatchRow.style.display = visibleCount === 0 ? '' : 'none';
        }
        if (countBadge) {
            countBadge.textContent = `Showing ${visibleCount} of ${rows.length} entries`;
        }
    }

    if (searchInput) {
        searchInput.addEventListener('input', applyFilters);
    }

    filterButtons.forEach(btn => {
        btn.addEventListener('click', () => {
            currentStatus = btn.getAttribute('data-status-filter') || 'ALL';
            filterButtons.forEach(b => b.setAttribute('aria-pressed', b === btn ? 'true' : 'false'));
            applyFilters();
        });
    });
});
