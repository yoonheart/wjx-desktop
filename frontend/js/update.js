/**
 * 版本展示与更新提示。
 *
 * 行为约定：
 * - 启动时静默检查一次新版本：失败/无更新都不打扰；
 * - 查到新版本就缓存，并显示首页横幅与设置入口红点；
 * - 更新包统一放在百度网盘，程序只负责打开网盘链接（不在程序内下载）。
 */
(function () {
    'use strict';

    const CACHE_KEY = 'wjx_update_cache';
    // 「不再提示」：记住用户跳过的版本号，同一个版本不再弹横幅/红点
    const SKIP_KEY = 'wjx_update_skip';
    const PAN_URL = 'https://pan.baidu.com/s/13Fk-HinYvh1fD_7NsYQPXA?pwd=uaja';

    function $id(id) {
        return document.getElementById(id);
    }

    function readCache() {
        try {
            const raw = localStorage.getItem(CACHE_KEY);
            return raw ? JSON.parse(raw) : null;
        } catch (e) {
            return null;
        }
    }

    function writeCache(data) {
        try {
            localStorage.setItem(CACHE_KEY, JSON.stringify({
                latest: data.latest,
                notes: data.notes || '',
                html_url: data.html_url || '',
                cached_at: Date.now()
            }));
        } catch (e) { /* 存储不可用就只在本轮生效 */ }
    }

    function clearCache() {
        try { localStorage.removeItem(CACHE_KEY); } catch (e) { /* 忽略 */ }
    }

    function readSkip() {
        try {
            return localStorage.getItem(SKIP_KEY) || '';
        } catch (e) {
            return '';
        }
    }

    function writeSkip(version) {
        try {
            localStorage.setItem(SKIP_KEY, String(version || ''));
        } catch (e) { /* 忽略 */ }
    }

    function showBanner(data) {
        // 有新版本就一直给设置按钮点红点（「不再提示」只关横幅，不关红点）
        const gear = $id('settingsBtn');
        if (gear) gear.classList.add('has-update');

        // 用户对这个版本点过「不再提示」就不再弹横幅
        if (data && data.latest && readSkip() === String(data.latest)) {
            const bannerOnly = $id('updateBanner');
            if (bannerOnly) bannerOnly.classList.add('is-hidden');
            return;
        }
        const banner = $id('updateBanner');
        if (banner) {
            $id('updateBannerVersion').textContent = data.latest || '';
            banner.classList.remove('is-hidden');
        }
    }

    function hideBanner() {
        const banner = $id('updateBanner');
        if (banner) banner.classList.add('is-hidden');
        const gear = $id('settingsBtn');
        if (gear) gear.classList.remove('has-update');
    }

    async function fetchCheck() {
        const response = await fetch('/api/update/check');
        const body = await response.json();
        if (!body || body.code !== 1) {
            throw new Error((body && body.msg) || '检查失败');
        }
        return body.data || {};
    }

    function renderUpdateBox(data) {
        $id('settingsModal').classList.add('has-new-version');
        $id('updatePanel').classList.remove('is-hidden');
        $id('updateUpToDate').classList.add('is-hidden');
        $id('latestVersion').textContent = data.latest || '';
        $id('updateNotes').textContent = (data.notes || '').trim() || '（本次更新没有说明）';
        const link = $id('updateHtmlLink');
        if (link) {
            const url = data.html_url || '';
            link.href = url || '#';
            link.style.display = url ? '' : 'none';
        }
    }

    function renderUpToDate() {
        $id('settingsModal').classList.remove('has-new-version');
        $id('updateUpToDate').classList.remove('is-hidden');
        $id('updatePanel').classList.add('is-hidden');
    }

    function applyCheckResult(data) {
        if (data.current && $id('settingsVersion')) {
            $id('settingsVersion').textContent = 'v' + data.current;
        }
        if (data.update_available) {
            writeCache(data);
            showBanner(data);
            renderUpdateBox(data);
        } else {
            clearCache();
            hideBanner();
            renderUpToDate();
        }
    }

    async function openPan() {
        try {
            const response = await fetch('/api/update/open', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url: PAN_URL })
            });
            const body = await response.json();
            if (!body || body.code !== 1) {
                throw new Error((body && body.msg) || '打开失败');
            }
        } catch (e) {
            showAlert('打开网盘失败：' + e.message, 'error');
        }
    }

    document.addEventListener('DOMContentLoaded', async function () {
        const gear = $id('settingsBtn');
        if (!gear) {
            return;
        }
        gear.addEventListener('click', function () {
            $id('settingsModal').classList.add('is-open');
        });
        const closeBtn = $id('settingsModal').querySelector('.close');
        if (closeBtn) {
            closeBtn.addEventListener('click', function () {
                $id('settingsModal').classList.remove('is-open');
            });
        }

        try {
            const response = await fetch('/api/update/version');
            const body = await response.json();
            const current = (body.data || {}).current || '';
            if ($id('settingsVersion')) {
                $id('settingsVersion').textContent = 'v' + current;
            }
        } catch (e) { /* 版本接口失败不影响使用 */ }

        $id('checkUpdateBtn').addEventListener('click', async function () {
            const btn = $id('checkUpdateBtn');
            btn.disabled = true;
            btn.textContent = '检查中…';
            $id('updatePanel').classList.add('is-hidden');
            $id('updateUpToDate').classList.add('is-hidden');
            try {
                applyCheckResult(await fetchCheck());
            } catch (e) {
                showAlert('检查更新失败：' + e.message, 'error');
            } finally {
                btn.disabled = false;
                btn.textContent = '检查更新';
            }
        });

        const panBtn = $id('updatePanBtn');
        if (panBtn) {
            panBtn.addEventListener('click', openPan);
        }
        const laterBtn = $id('updateLaterBtn');
        if (laterBtn) {
            laterBtn.addEventListener('click', function () {
                $id('updatePanel').classList.add('is-hidden');
            });
        }
        const skipBtn = $id('updateBannerSkip');
        if (skipBtn) {
            skipBtn.addEventListener('click', function () {
                writeSkip($id('updateBannerVersion').textContent || '');
                const banner = $id('updateBanner');
                if (banner) banner.classList.add('is-hidden');
            });
        }
        const bannerBtn = $id('updateBannerBtn');
        if (bannerBtn) {
            bannerBtn.addEventListener('click', function () {
                gear.click();
            });
        }

        // 启动静默检查：失败/无更新都不打扰；有更新则缓存并提示；
        // 检查失败但之前缓存过新版本提示的，继续用缓存提示。
        try {
            applyCheckResult(await fetchCheck());
        } catch (e) {
            const cached = readCache();
            if (cached && cached.latest) {
                showBanner(cached);
            }
        }
    });
})();
