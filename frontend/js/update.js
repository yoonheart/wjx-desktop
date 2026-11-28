/**
 * 版本展示与更新管理。
 *
 * 行为约定：
 * - 每次启动静默检查一次新版本：失败/无更新都不打扰；
 * - 查到新版本就缓存到 localStorage，并显示首页横幅与设置入口红点；
 * - 「立即更新」走程序内下载（带进度条），下载完成后重启应用更新。
 */
(function () {
    'use strict';

    const CACHE_KEY = 'wjx_update_cache';
    // 「不再提示」：记住用户跳过的版本号，同一个版本不再弹横幅/红点
    const SKIP_KEY = 'wjx_update_skip';
    let currentDownloadUrl = '';
    let downloadTimer = null;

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
                download_url: data.download_url || '',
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

    function fmtBytes(size) {
        const value = Number(size) || 0;
        if (value >= 1024 * 1024) {
            return (value / 1024 / 1024).toFixed(1) + ' MB';
        }
        return Math.max(0, Math.round(value / 1024)) + ' KB';
    }

    function showBanner(data) {
        // 用户对这个版本点过「不再提示」就别再打扰
        if (data && data.latest && readSkip() === String(data.latest)) {
            hideBanner();
            return;
        }
        const banner = $id('updateBanner');
        if (banner) {
            $id('updateBannerVersion').textContent = data.latest || '';
            banner.classList.remove('is-hidden');
        }
        const gear = $id('settingsBtn');
        if (gear) gear.classList.add('has-update');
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
        $id('updatePanel').classList.remove('is-hidden');
        $id('updateUpToDate').classList.add('is-hidden');
        $id('updateDone').classList.add('is-hidden');
        $id('updateProgress').classList.add('is-hidden');
        $id('latestVersion').textContent = data.latest || '';
        $id('updateNotes').textContent = (data.notes || '').trim() || '（本次更新没有说明）';
        const link = $id('updateHtmlLink');
        if (link) {
            const url = data.html_url || '';
            link.href = url || '#';
            link.style.display = url ? '' : 'none';
        }
        $id('updateBar').style.width = '0%';
        $id('updatePercent').textContent = '0';
        $id('updateBytes').textContent = '0 KB / 0 KB';
        $id('updateProgress').classList.add('is-hidden');
        const btn = $id('updateNowBtn');
        btn.classList.remove('is-hidden');
        btn.disabled = !data.download_url;
        btn.textContent = data.download_url ? '立即更新' : '更新包未就绪';
    }

    function renderUpToDate() {
        $id('updateUpToDate').classList.remove('is-hidden');
        $id('updatePanel').classList.add('is-hidden');
        $id('updateDone').classList.add('is-hidden');
        $id('updateProgress').classList.add('is-hidden');
    }

    function applyCheckResult(data) {
        if (data.current) {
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

    async function startDownload() {
        if (!currentDownloadUrl) {
            showAlert('暂无可下载的更新包', 'error');
            return;
        }
        const btn = $id('updateNowBtn');
        btn.disabled = true;
        btn.textContent = '下载中…';
        $id('updateProgress').classList.remove('is-hidden');
        try {
            await fetch('/api/update/download', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url: currentDownloadUrl })
            });
            pollProgress();
        } catch (e) {
            btn.disabled = false;
            btn.textContent = '立即更新';
            showAlert('下载启动失败：' + e, 'error');
        }
    }

    function pollProgress() {
        if (downloadTimer) clearInterval(downloadTimer);
        downloadTimer = setInterval(async function () {
            try {
                const response = await fetch('/api/update/progress');
                const body = await response.json();
                const st = body.data || {};
                const pct = st.total > 0
                    ? Math.min(100, Math.round((st.received || 0) / st.total * 100))
                    : 0;
                $id('updateBar').style.width = pct + '%';
                $id('updatePercent').textContent = pct;
                const via = st.attempt > 1 ? ('第 ' + st.attempt + ' 次尝试 · ' + (st.via || '')) : '';
                $id('updateBytes').textContent = (via ? via + ' · ' : '')
                    + fmtBytes(st.received) + ' / ' + fmtBytes(st.total);
                if (st.state === 'done') {
                    clearInterval(downloadTimer);
                    downloadTimer = null;
                    $id('updateBar').style.width = '100%';
                    $id('updatePercent').textContent = 100;
                    $id('updateProgress').classList.add('is-hidden');
                    $id('updateNowBtn').classList.add('is-hidden');
                    $id('updateDone').classList.remove('is-hidden');
                } else if (st.state === 'error') {
                    clearInterval(downloadTimer);
                    downloadTimer = null;
                    $id('updateProgress').classList.add('is-hidden');
                    $id('updateNowBtn').disabled = false;
                    $id('updateNowBtn').textContent = '重试下载';
                    showAlert('下载失败：' + (st.error || '未知错误')
                        + '。可点右上角「查看公告」用浏览器下载。', 'error');
                }
            } catch (e) { /* 单次轮询失败继续下一次 */ }
        }, 500);
    }

    async function applyUpdate() {
        const btn = $id('applyUpdateBtn');
        btn.disabled = true;
        btn.textContent = '正在重启…';
        try {
            await fetch('/api/update/apply', { method: 'POST' });
        } catch (e) { /* 程序马上退出，请求中断是预期行为 */ }
        setTimeout(function () {
            btn.textContent = '程序将自动重启，若没有请手动打开。';
        }, 1500);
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
            $id('homeVersion').textContent = 'v' + current;
            $id('settingsVersion').textContent = 'v' + current;
        } catch (e) { /* 版本接口失败不影响使用 */ }

        $id('checkUpdateBtn').addEventListener('click', async function () {
            const btn = $id('checkUpdateBtn');
            btn.disabled = true;
            btn.textContent = '检查中…';
            $id('updatePanel').classList.add('is-hidden');
            $id('updateUpToDate').classList.add('is-hidden');
            try {
                const data = await fetchCheck();
                applyCheckResult(data);
                currentDownloadUrl = data.download_url || '';
            } catch (e) {
                showAlert('检查更新失败：' + e.message, 'error');
            } finally {
                btn.disabled = false;
                btn.textContent = '检查更新';
            }
        });
        $id('updateNowBtn').addEventListener('click', startDownload);
        const browserBtn = $id('updateBrowserBtn');
        if (browserBtn) {
            browserBtn.addEventListener('click', async function () {
                const target = currentDownloadUrl || $id('updateHtmlLink').href;
                if (!target || target === '#') {
                    showAlert('暂无可下载的地址', 'error');
                    return;
                }
                try {
                    const response = await fetch('/api/update/open', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ url: target })
                    });
                    const body = await response.json();
                    if (!body || body.code !== 1) {
                        throw new Error((body && body.msg) || '打开失败');
                    }
                } catch (e) {
                    showAlert('打开浏览器失败：' + e.message, 'error');
                }
            });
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
                hideBanner();
            });
        }
        $id('applyUpdateBtn').addEventListener('click', applyUpdate);
        const bannerBtn = $id('updateBannerBtn');
        if (bannerBtn) {
            bannerBtn.addEventListener('click', function () {
                gear.click();
            });
        }

        // 启动静默检查：失败/无更新都不打扰；有更新则缓存并提示；
        // 检查失败但之前缓存过新版本提示的，继续用缓存提示。
        try {
            const data = await fetchCheck();
            applyCheckResult(data);
            currentDownloadUrl = data.download_url || '';
        } catch (e) {
            const cached = readCache();
            if (cached && cached.latest) {
                showBanner(cached);
            }
        }
    });
})();
