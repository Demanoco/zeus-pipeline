/**
 * S3 Browser — Frontend App
 * Просмотр и скачивание файлов из S3
 */

(function () {
    'use strict';

    const API_BASE = '';

    // ===== Доступные корни хранилища =====
    const ROOTS = [
        { prefix: 'book/', label: 'Учебные материалы' },
        { prefix: 'download/', label: 'Книги Zeus' },
    ];
    const DEFAULT_ROOT = 'book/';

    // ===== State =====
    let rootPrefix = localStorage.getItem('s3b_root') || DEFAULT_ROOT;
    if (!ROOTS.some(r => r.prefix === rootPrefix)) rootPrefix = DEFAULT_ROOT;

    let currentPath = rootPrefix;
    let isSearching = false;
    let searchQuery = '';

    let lastData = null;      // последний ответ /api/files
    let lastSearch = null;    // { query, files } последнего поиска

    let sortKey = localStorage.getItem('s3b_sortKey') || 'name';
    let sortDir = localStorage.getItem('s3b_sortDir') || 'asc';

    // ===== DOM refs =====
    const $ = (id) => document.getElementById(id);
    const fileList = $('fileList');
    const breadcrumbs = $('breadcrumbs');
    const statusInfo = $('statusInfo');
    const fileCount = $('fileCount');
    const searchInput = $('searchInput');
    const searchBtn = $('searchBtn');
    const sortSelect = $('sortSelect');
    const rootSelect = $('rootSelect');

    // ===== Сортировка =====
    function compareByName(a, b) {
        return String(a.name || '').localeCompare(String(b.name || ''), 'ru');
    }

    function sortItems(folders, files) {
        const dir = sortDir === 'desc' ? -1 : 1;
        folders.sort((a, b) => compareByName(a, b) * dir);

        files.sort((a, b) => {
            let r;
            if (sortKey === 'size') {
                r = ((a.size || 0) - (b.size || 0)) * dir;
            } else if (sortKey === 'date') {
                r = ((a.lastModified ? new Date(a.lastModified).getTime() : 0) -
                     (b.lastModified ? new Date(b.lastModified).getTime() : 0)) * dir;
            } else {
                r = compareByName(a, b) * dir;
            }
            // равные значения — стабильный порядок по названию
            return r !== 0 ? r : compareByName(a, b);
        });

        return { folders, files };
    }

    // ===== Копии одного файла (имя без хвоста _hash) =====
    function baseName(name) {
        return String(name).replace(/_[0-9a-f]{8}(\.[A-Za-z0-9]+)$/, '$1');
    }

    function buildCopyIndex(files) {
        const idx = {};
        for (const f of files) {
            const b = baseName(f.name);
            idx[b] = (idx[b] || 0) + 1;
        }
        return idx;
    }

    function copiesBadge(count) {
        return count > 1
            ? `<span class="copies-badge" title="Файлов с таким же названием (разные сборки): ${count}">×${count}</span>`
            : '';
    }

    // ===== Load files =====
    async function loadFiles(prefix) {
        isSearching = false;
        searchQuery = '';
        currentPath = prefix;
        fileList.innerHTML = '<div class="loading">⏳ Загрузка...</div>';

        try {
            const resp = await fetch(API_BASE + '/api/files?prefix=' + encodeURIComponent(prefix));
            const data = await resp.json();

            if (!data.success) {
                fileList.innerHTML = `<div class="empty-state"><div class="empty-state-text">❌ ${data.error}</div></div>`;
                return;
            }

            lastData = data;
            renderFiles(data);
            renderBreadcrumbs(data.currentPath);
            statusInfo.textContent = '📂 ' + data.currentPath;
            const total = (data.folders?.length || 0) + (data.files?.length || 0);
            fileCount.textContent = total > 0 ? `${total} элементов` : 'пусто';

        } catch (err) {
            fileList.innerHTML = `<div class="empty-state"><div class="empty-state-text">❌ Ошибка подключения: ${err.message}</div></div>`;
        }
    }

    // ===== Render files =====
    function renderFiles(data) {
        const folders = (data.folders || []).slice();
        const files = (data.files || []).slice();

        if (folders.length === 0 && files.length === 0) {
            fileList.innerHTML = `
                <div class="empty-state">
                    <div class="empty-state-icon">📭</div>
                    <div class="empty-state-text">Папка пуста</div>
                </div>`;
            return;
        }

        sortItems(folders, files);
        const copies = buildCopyIndex(files);

        let html = '';

        // Back navigation
        if (data.parentPath && data.currentPath !== rootPrefix) {
            html += `
                <div class="file-item" onclick="navigateTo('${escapeHtml(data.parentPath)}')">
                    <span class="file-icon">🔙</span>
                    <div class="file-info">
                        <div class="file-name folder">.. (на уровень выше)</div>
                    </div>
                </div>`;
        }

        // Folders
        for (const folder of folders) {
            html += `
                <div class="file-item" onclick="navigateTo('${escapeHtml(folder.path)}')">
                    <span class="file-icon">${folder.icon}</span>
                    <div class="file-info">
                        <div class="file-name folder">${escapeHtml(folder.name)}/</div>
                    </div>
                    <span class="file-size">папка</span>
                </div>`;
        }

        // Files
        for (const file of files) {
            const viewUrl = API_BASE + '/api/download?path=' + encodeURIComponent(file.path);
            const dlUrl = API_BASE + '/api/download/force?path=' + encodeURIComponent(file.path);

            const isPreviewable = ['.pdf', '.txt', '.jpg', '.jpeg', '.png', '.gif'].includes(file.extension);

            html += `
                <div class="file-item">
                    <span class="file-icon">${file.icon}</span>
                    <div class="file-info">
                        <div class="file-name" ${isPreviewable ? `onclick="window.open('${viewUrl}', '_blank')" style="cursor:pointer;color:#6c63ff;"` : ''}>${escapeHtml(file.name)}</div>
                        <div class="file-meta">
                            <span>${file.lastModifiedFormatted}</span>
                            ${copiesBadge(copies[baseName(file.name)] || 1)}
                        </div>
                    </div>
                    <span class="file-size">${file.sizeFormatted}</span>
                    <div class="file-actions">
                        <a href="${dlUrl}" class="btn-download" target="_blank" title="Скачать">⬇ Скачать</a>
                        ${isPreviewable ? `<a href="${viewUrl}" class="btn-download" target="_blank" title="Просмотр">👁 Открыть</a>` : ''}
                    </div>
                </div>`;
        }

        fileList.innerHTML = html;
    }

    // ===== Breadcrumbs =====
    function rootLabel(prefix) {
        const r = ROOTS.find(x => x.prefix === prefix);
        return r ? r.label : prefix;
    }

    function renderBreadcrumbs(prefix) {
        const parts = String(prefix).replace(rootPrefix, '').split('/').filter(Boolean);
        let html = `<span class="crumb" onclick="navigateTo('${rootPrefix}')">📁 ${escapeHtml(rootLabel(rootPrefix))}</span>`;

        let accum = rootPrefix;
        for (let i = 0; i < parts.length; i++) {
            accum += parts[i] + '/';
            const isLast = i === parts.length - 1;
            html += `<span class="crumb-sep">›</span>`;
            if (isLast) {
                html += `<span class="crumb crumb-current">${escapeHtml(parts[i])}</span>`;
            } else {
                html += `<span class="crumb" onclick="navigateTo('${accum}')">${escapeHtml(parts[i])}</span>`;
            }
        }

        breadcrumbs.innerHTML = html;
    }

    // ===== Search =====
    async function searchFiles(query) {
        if (!query.trim()) {
            loadFiles(currentPath);
            return;
        }

        isSearching = true;
        searchQuery = query;
        fileList.innerHTML = '<div class="loading">🔍 Поиск...</div>';

        try {
            const resp = await fetch(API_BASE + '/api/search?q=' + encodeURIComponent(query) +
                                     '&prefix=' + encodeURIComponent(rootPrefix));
            const data = await resp.json();

            if (!data.success || data.files.length === 0) {
                fileList.innerHTML = `
                    <div class="search-results-header">
                        <span class="back-btn" onclick="loadFiles('${rootPrefix}')">← Назад</span>
                        Поиск: "${escapeHtml(query)}"
                    </div>
                    <div class="empty-state">
                        <div class="empty-state-icon">🔍</div>
                        <div class="empty-state-text">Ничего не найдено</div>
                    </div>`;
                statusInfo.textContent = '🔍 Поиск: ' + query;
                fileCount.textContent = '0 результатов';
                return;
            }

            lastSearch = { query: query, files: data.files };
            renderSearchResults(query, data.files);

        } catch (err) {
            fileList.innerHTML = `<div class="empty-state"><div class="empty-state-text">❌ ${err.message}</div></div>`;
        }
    }

    function renderSearchResults(query, rawFiles) {
        const files = rawFiles.slice();
        const dir = sortDir === 'desc' ? -1 : 1;
        files.sort((a, b) => {
            let r;
            if (sortKey === 'date') {
                r = ((a.lastModified ? new Date(a.lastModified).getTime() : 0) -
                     (b.lastModified ? new Date(b.lastModified).getTime() : 0)) * dir;
            } else if (sortKey === 'size') {
                r = 0; // /api/search не отдаёт размер в байтах — сортируем по названию
            } else {
                r = compareByName(a, b) * dir;
            }
            return r !== 0 ? r : compareByName(a, b);
        });

        const copies = buildCopyIndex(files);

        let html = `
            <div class="search-results-header">
                <span class="back-btn" onclick="loadFiles('${rootPrefix}')">← Назад</span>
                Поиск: "${escapeHtml(query)}" — ${files.length} результатов
            </div>`;

        for (const file of files) {
            const dlUrl = API_BASE + '/api/download/force?path=' + encodeURIComponent(file.path);

            html += `
                <div class="file-item">
                    <span class="file-icon">${file.icon}</span>
                    <div class="file-info">
                        <div class="file-name">${escapeHtml(file.name)}</div>
                        <div class="file-meta">
                            <span>${file.lastModifiedFormatted}</span>
                            ${copiesBadge(copies[baseName(file.name)] || 1)}
                        </div>
                    </div>
                    <span class="file-size">${file.sizeFormatted}</span>
                    <div class="file-actions">
                        <a href="${dlUrl}" class="btn-download" target="_blank">⬇ Скачать</a>
                        <span class="btn-download" style="cursor:pointer;" onclick="navigateToFileParent('${escapeHtml(file.path)}')">📁 Папка</span>
                    </div>
                </div>`;
        }

        fileList.innerHTML = html;
        statusInfo.textContent = '🔍 Поиск: ' + query;
        fileCount.textContent = files.length + ' результатов';
    }

    // ===== Перерисовка текущего вида (после смены сортировки) =====
    function rerender() {
        if (isSearching && lastSearch) {
            renderSearchResults(lastSearch.query, lastSearch.files);
        } else if (lastData) {
            renderFiles(lastData);
        }
    }

    // ===== Navigate to parent folder of a file =====
    window.navigateToFileParent = function (filePath) {
        const parts = filePath.split('/');
        parts.pop(); // remove filename
        const parent = parts.join('/') + '/';
        searchBtn.textContent = 'Найти';
        searchInput.value = '';
        loadFiles(parent);
    };

    // ===== Root / sort switchers =====
    window.changeRoot = function (prefix) {
        if (!ROOTS.some(r => r.prefix === prefix)) return;
        rootPrefix = prefix;
        localStorage.setItem('s3b_root', prefix);
        searchBtn.textContent = 'Найти';
        searchInput.value = '';
        loadFiles(prefix);
    };

    window.changeSort = function (value) {
        const parts = String(value).split('-');
        sortKey = parts[0] || 'name';
        sortDir = parts[1] || 'asc';
        localStorage.setItem('s3b_sortKey', sortKey);
        localStorage.setItem('s3b_sortDir', sortDir);
        rerender();
    };

    // ===== Keyboard shortcut =====
    searchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            searchBtn.click();
        }
    });

    searchBtn.addEventListener('click', () => {
        const q = searchInput.value.trim();
        if (q) searchFiles(q);
        else loadFiles(currentPath);
    });

    // ===== Utility =====
    function escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text || '';
        return div.innerHTML;
    }

    // ===== Global (for onclick) =====
    window.navigateTo = function (path) {
        if (isSearching) {
            searchBtn.textContent = 'Найти';
            searchInput.value = '';
        }
        loadFiles(path);
    };

    // ===== Init =====
    if (rootSelect) {
        rootSelect.innerHTML = ROOTS
            .map(r => `<option value="${r.prefix}">${escapeHtml(r.label)}</option>`)
            .join('');
        rootSelect.value = rootPrefix;
    }
    if (sortSelect) {
        const val = sortKey + '-' + sortDir;
        sortSelect.value = val;
        if (sortSelect.value !== val) { sortKey = 'name'; sortDir = 'asc'; sortSelect.value = 'name-asc'; }
    }

    loadFiles(rootPrefix);

})();
