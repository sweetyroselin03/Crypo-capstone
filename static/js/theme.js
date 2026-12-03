(function () {
    const STORAGE_KEY = 'crypto-cp-theme';

    function safeGetStoredTheme() {
        try {
            const val = localStorage.getItem(STORAGE_KEY);
            if (val === 'light' || val === 'dark' || val === 'system') {
                return val;
            }
        } catch (e) {
            // Storage may be unavailable in restricted contexts
        }
        return 'system';
    }

    function safeSetStoredTheme(mode) {
        try {
            localStorage.setItem(STORAGE_KEY, mode);
        } catch (e) {
            // Ignore storage failures safely
        }
    }

    function resolveTheme(mode) {
        if (mode === 'light' || mode === 'dark') return mode;
        const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
        return prefersDark ? 'dark' : 'light';
    }

    function applyTheme(mode) {
        const effective = resolveTheme(mode);
        const root = document.documentElement;
        root.setAttribute('data-theme', effective);
        root.setAttribute('data-theme-mode', mode);

        const buttons = document.querySelectorAll('[data-theme-option]');
        buttons.forEach(btn => {
            const opt = btn.getAttribute('data-theme-option');
            const isSelected = opt === mode;
            btn.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
        });

        window.dispatchEvent(new CustomEvent('themechange', {
            detail: { mode, effective }
        }));
    }

    function initThemeControls() {
        const currentMode = safeGetStoredTheme();
        applyTheme(currentMode);

        document.querySelectorAll('[data-theme-option]').forEach(btn => {
            btn.addEventListener('click', () => {
                const mode = btn.getAttribute('data-theme-option');
                safeSetStoredTheme(mode);
                applyTheme(mode);
            });
        });

        if (window.matchMedia) {
            const mq = window.matchMedia('(prefers-color-scheme: dark)');
            const onOsChange = () => {
                if (safeGetStoredTheme() === 'system') {
                    applyTheme('system');
                }
            };
            if (mq.addEventListener) {
                mq.addEventListener('change', onOsChange);
            } else if (mq.addListener) {
                mq.addListener(onOsChange);
            }
        }

        // Responsive mobile navbar menu toggle
        const navToggleBtn = document.getElementById('navToggleBtn');
        const mainNavLinks = document.getElementById('mainNavLinks');
        if (navToggleBtn && mainNavLinks) {
            navToggleBtn.addEventListener('click', () => {
                const expanded = navToggleBtn.getAttribute('aria-expanded') === 'true';
                navToggleBtn.setAttribute('aria-expanded', expanded ? 'false' : 'true');
                mainNavLinks.classList.toggle('open', !expanded);
            });
        }
    }

    window.CryptoTheme = {
        getMode: safeGetStoredTheme,
        getEffectiveTheme: () => resolveTheme(safeGetStoredTheme()),
        setMode: (mode) => {
            safeSetStoredTheme(mode);
            applyTheme(mode);
        }
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initThemeControls);
    } else {
        initThemeControls();
    }
})();
