/**
 * Bilibili 音频下载器 - 前端交互逻辑
 */

// ========== 部署在子路径时的 API 前缀 ==========
// 线上通过 nginx 以 /music/ 子路径反代，nginx 的 sub_filter 只会改写 HTML 里
// 的静态资源引用，不会改写 JS 里的 fetch('/xxx')。若直接用根路径请求，
// 会打到 nginx 的 location / （另一个应用）并拿回 HTML，导致 JSON 解析失败。
// 这里从当前页面路径推导前缀：/music/ -> "/music"，直连 8000 时 -> ""。
const BASE_PATH = (() => {
    // pathname 形如 /music/ 或 /music/index.html；取到应用所在的那一段
    const m = window.location.pathname.match(/^\/(music)(?:\/|$)/);
    return m ? '/' + m[1] : '';
})();

// 拼接 API 路径：api('/files') -> '/music/files'
function api(path) {
    return BASE_PATH + path;
}

// DOM 元素
const downloadForm = document.getElementById('downloadForm');
const urlInput = document.getElementById('urlInput');
const downloadBtn = document.getElementById('downloadBtn');
const btnText = document.querySelector('.btn-text');
const btnLoading = document.querySelector('.btn-loading');
const progressContainer = document.getElementById('progressContainer');
const progressText = document.getElementById('progressText');
const progressPercent = document.getElementById('progressPercent');
const progressFill = document.getElementById('progressFill');
const resultContainer = document.getElementById('resultContainer');
const successText = document.getElementById('successText');
const downloadLink = document.getElementById('downloadLink');
const errorContainer = document.getElementById('errorContainer');
const errorText = document.getElementById('errorText');
const taskCenterEl = document.getElementById('taskCenter');
const taskListEl = document.getElementById('taskList');
const clearDoneTasksBtn = document.getElementById('clearDoneTasksBtn');
const filesList = document.getElementById('filesList');

// 播放器元素
const playerSection = document.getElementById('playerSection');
const playerTitle = document.getElementById('playerTitle');
const playerArtist = document.getElementById('playerArtist');
const playBtn = document.getElementById('playBtn');
const prevBtn = document.getElementById('prevBtn');
const nextBtn = document.getElementById('nextBtn');
const progressBar = document.getElementById('progressBar');
const volumeBar = document.getElementById('volumeBar');
const playModeBtn = document.getElementById('playModeBtn');
const playModeLabel = document.getElementById('playModeLabel');
const playbackRateSel = document.getElementById('playbackRate');
const currentTimeEl = document.getElementById('currentTime');
const totalTimeEl = document.getElementById('totalTime');
const audioPlayer = document.getElementById('audioPlayer');
const vinylRecord = document.getElementById('vinylRecord');

// 歌词相关元素
const lyricsSection = document.getElementById('lyricsSection');
const lyricsContent = document.getElementById('lyricsContent');
const lyricsCollapseBtn = document.getElementById('lyricsCollapseBtn');

// 歌单相关元素
const playlistSection = document.getElementById('playlistSection');
const playlistList = document.getElementById('playlistList');
const newPlaylistName = document.getElementById('newPlaylistName');
const createPlaylistBtn = document.getElementById('createPlaylistBtn');
const addToPlaylistBtn = document.getElementById('addToPlaylistBtn');
const selectAllCheckbox = document.getElementById('selectAll');
const selectionBar = document.getElementById('selectionBar');
const selectionCount = document.getElementById('selectionCount');
const selectionAddBtn = document.getElementById('selectionAddBtn');
const selectionClearBtn = document.getElementById('selectionClearBtn');

// 模态框元素
const playlistModal = document.getElementById('playlistModal');
const playlistModalList = document.getElementById('playlistModalList');
const closeModalBtn = document.getElementById('closeModalBtn');
const shareModal = document.getElementById('shareModal');
const shareTrackName = document.getElementById('shareTrackName');
const shareLinkInput = document.getElementById('shareLinkInput');
const copyShareLinkBtn = document.getElementById('copyShareLinkBtn');
const openShareLink = document.getElementById('openShareLink');
const closeShareModalBtn = document.getElementById('closeShareModalBtn');
const sharePermanent = document.getElementById('sharePermanent');
const shareExpiry = document.getElementById('shareExpiry');
const shareTip = document.getElementById('shareTip');
let shareCurrentFilename = null;
let shareReqSeq = 0;

// 搜索相关元素
const searchInput = document.getElementById('searchInput');
const searchBtn = document.getElementById('searchBtn');
const searchResults = document.getElementById('searchResults');
const searchModeButtons = document.querySelectorAll('.search-mode-btn');
const searchLoadMore = document.getElementById('searchLoadMore');
const searchClearBtn = document.getElementById('searchClearBtn');

// 搜索状态
let searchMode = 'video';  // 'video' | 'author'
let searchPage = 1;
let searchKeyword = '';
let searchLoading = false;
let searchHasMore = false;
let searchSeenBvids = new Set();
let searchRequestSeq = 0;

const SEARCH_PLACEHOLDERS = {
    video: '搜索 Bilibili 视频...',
    author: '输入 UP 主名，例如：影视飓风',
};

let eventSource = null;

// 歌单变量（区分用户歌单和播放列表）
let currentPlaylist = [];
let currentPlaylistId = null;  // null = 从曲库播放；否则为用户歌单 id
let playlist = [];  // 文件列表
let currentIndex = -1;
let isPlaying = false;
let pendingSeek = null;   // 拖动/跳转后等待 seeked 的目标时间，避免旧时间回弹进度条
let selectedFiles = new Set();
let userPlaylists = [];

// 歌词状态
let currentLyrics = '';       // ASR 转写的纯文本歌词
let lyricsVisible = true;
let currentTrackName = '';     // 当前播放歌曲文件名（清空歌词用）

// 播放模式与倍速
const PLAY_MODES = [
    { id: 'order', label: '顺序', title: '顺序播放' },
    { id: 'repeat', label: '循环', title: '列表循环' },
    { id: 'single', label: '单曲', title: '单曲循环' },
    { id: 'shuffle', label: '随机', title: '随机播放' },
];
let playMode = localStorage.getItem('music_play_mode') || 'order';
if (!PLAY_MODES.some(m => m.id === playMode)) playMode = 'order';

// ========== 歌单功能（使用后端 API）==========

// 从服务器加载歌单
async function loadPlaylists() {
    try {
        const response = await fetch(api('/playlists'));
        const data = await response.json();
        userPlaylists = data.playlists || [];
    } catch (e) {
        console.error('加载歌单失败:', e);
        userPlaylists = [];
    }
    // 歌单请求可能比 /files 晚回来，这里主动渲染一次，避免歌单区一直停在"暂无歌单"
    renderPlaylists();
    return userPlaylists;
}

// 创建歌单
async function createPlaylist(name) {
    if (!name.trim()) {
        alert('请输入歌单名称');
        return false;
    }
    try {
        const response = await fetch(api('/playlists'), {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: `name=${encodeURIComponent(name.trim())}`
        });
        const data = await response.json();
        userPlaylists.push(data.playlist);
        renderPlaylists();
        return true;
    } catch (e) {
        console.error('创建歌单失败:', e);
        alert('创建歌单失败');
        return false;
    }
}

// 删除歌单
async function deletePlaylist(playlistId) {
    if (!confirm('确定要删除这个歌单吗？')) return;
    try {
        await fetch(api(`/playlists/${playlistId}`), { method: 'DELETE' });
        userPlaylists = userPlaylists.filter(p => p.id !== playlistId);
        renderPlaylists();
    } catch (e) {
        console.error('删除歌单失败:', e);
        alert('删除歌单失败');
    }
}

// 重命名歌单
async function renamePlaylist(playlistId) {
    const playlist = userPlaylists.find(p => p.id === playlistId);
    if (!playlist) return;
    const newName = prompt('请输入新名称:', playlist.name);
    if (newName && newName.trim()) {
        try {
            await fetch(api(`/playlists/${playlistId}`), {
                method: 'PUT',
                headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                body: `name=${encodeURIComponent(newName.trim())}`
            });
            playlist.name = newName.trim();
            renderPlaylists();
        } catch (e) {
            console.error('重命名歌单失败:', e);
            alert('重命名歌单失败');
        }
    }
}

// 添加歌曲到歌单
async function addSongsToPlaylist(playlistId, songNames) {
    const target = userPlaylists.find(p => p.id === playlistId);
    if (!target) return;
    try {
        const response = await fetch(api(`/playlists/${playlistId}/songs`), {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: `songs=${encodeURIComponent(JSON.stringify(songNames))}`
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        try {
            const data = await response.json();
            if (data.playlist && Array.isArray(data.playlist.songs)) {
                target.songs = data.playlist.songs;
            }
        } catch (_) {}
        for (const name of songNames) {
            if (!target.songs.includes(name)) {
                target.songs.push(name);
            }
        }
        // 立即重绘歌单，让数量与展开的歌曲列表马上更新，无需手动刷新页面
        renderPlaylists();
        alert(`已添加到歌单: ${target.name}`);
    } catch (e) {
        console.error('添加到歌单失败:', e);
        alert('添加到歌单失败');
    }
}

// 从歌单移除歌曲
async function removeSongFromPlaylist(playlistId, songName) {
    const userPlaylist = userPlaylists.find(p => p.id === playlistId);
    if (!userPlaylist) return;
    try {
        await fetch(api(`/playlists/${playlistId}/songs`), {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: `song=${encodeURIComponent(songName)}`
        });
        userPlaylist.songs = userPlaylist.songs.filter(s => s !== songName);
        renderPlaylists();
    } catch (e) {
        console.error('移除歌曲失败:', e);
    }
}

// 渲染歌单列表
function renderPlaylists() {
    // 始终显示歌单区域
    playlistSection.style.display = 'block';

    const existingFiles = new Set((playlist || []).map(f => f.name));
    const countSongs = (p) => {
        const songs = p.songs || [];
        // 文件列表已加载时按真实存在的歌曲计数，避免歌单数字与展开后数量不一致
        return existingFiles.size ? songs.filter(s => existingFiles.has(s)).length : songs.length;
    };

    if (userPlaylists.length > 0) {
        playlistList.innerHTML = userPlaylists.map(p => `
            <div class="playlist-item" data-id="${p.id}">
                <div class="playlist-header-row" onclick="togglePlaylistDetail('${p.id}')">
                    <div class="playlist-info">
                        <span class="playlist-name" title="${escapeAttr(p.name)}">${escapeHtml(p.name)}</span>
                        <span class="playlist-count">${countSongs(p)} 首</span>
                    </div>
                    <div class="playlist-actions">
                        <button onclick="event.stopPropagation(); playPlaylist('${p.id}')" title="播放歌单">▶</button>
                        <button onclick="event.stopPropagation(); renamePlaylist('${p.id}')" title="重命名">✎</button>
                        <button onclick="event.stopPropagation(); deletePlaylist('${p.id}')" title="删除歌单">✕</button>
                        <span class="playlist-toggle" id="toggle-${p.id}">▼</span>
                    </div>
                </div>
                <div class="playlist-detail" id="detail-${p.id}" style="display: none;">
                    ${renderPlaylistSongs(p)}
                </div>
            </div>
        `).join('');
    } else {
        playlistList.innerHTML = '<div class="empty-state">暂无歌单，请创建</div>';
    }
}

// 渲染歌单内的歌曲
function renderPlaylistSongs(userPlaylist) {
    if (!userPlaylist.songs || userPlaylist.songs.length === 0) {
        return '<div class="empty-state">歌单为空</div>';
    }

    // 如果文件列表还没加载，显示提示
    if (!playlist || playlist.length === 0) {
        return '<div class="empty-state">请等待文件加载完成</div>';
    }

    // 从全部文件中查找匹配的歌曲
    const songs = userPlaylist.songs
        .map(songName => playlist.find(f => f.name === songName))
        .filter(f => f);

    if (songs.length === 0) {
        return '<div class="empty-state">歌曲已不存在</div>';
    }

    return songs.map((file, idx) => `
        <div class="playlist-song-item" data-playlist-id="${userPlaylist.id}" data-song-index="${idx}" data-drag-key="${escapeAttr(file.name)}">
            <span class="drag-handle" title="拖动排序" aria-label="拖动排序">⋮⋮</span>
            <div class="song-cover">
                ${file.cover ? `<img src="${file.cover}" alt="封面" onerror="this.style.display='none'">` : '<span class="file-icon">🎵</span>'}
            </div>
            <span class="song-name" title="${escapeAttr(file.name.replace(/\.(mp3|m4a)$/i, ''))}">${escapeHtml(file.name.replace(/\.(mp3|m4a)$/i, ''))}</span>
            <button class="song-remove" data-playlist-id="${userPlaylist.id}" data-song-name="${escapeAttr(file.name)}" title="从歌单移除">✕</button>
        </div>
    `).join('');
}

// 展开/收起歌单详情
function togglePlaylistDetail(playlistId) {
    const detail = document.getElementById(`detail-${playlistId}`);
    const toggle = document.getElementById(`toggle-${playlistId}`);
    if (detail.style.display === 'none' || detail.style.display === '') {
        detail.style.display = 'block';
        // 等待一小段时间后添加展开类，触发动画
        setTimeout(() => detail.classList.add('expanded'), 10);
        toggle.style.transform = 'rotate(0deg)';
    } else {
        detail.classList.remove('expanded');
        setTimeout(() => {
            detail.style.display = 'none';
        }, 300); // 等待动画完成
        toggle.style.transform = 'rotate(-90deg)';
    }
}

// 播放歌单中的指定歌曲
function playPlaylistSong(playlistId, songIndex) {
    const userPlaylist = userPlaylists.find(p => p.id === playlistId);
    if (!userPlaylist || !userPlaylist.songs.length) return;

    const songs = userPlaylist.songs
        .map(songName => playlist.find(f => f.name === songName))
        .filter(f => f);

    if (songIndex >= 0 && songIndex < songs.length) {
        currentPlaylist = songs;
        currentPlaylistId = playlistId;
        currentIndex = songIndex;
        playTrack(songIndex);
    }
}

// 从歌单播放
function playPlaylist(playlistId) {
    const userPlaylist = userPlaylists.find(p => p.id === playlistId);
    if (!userPlaylist || userPlaylist.songs.length === 0) {
        alert('歌单为空');
        return;
    }
    // 从全部文件中查找匹配的歌曲
    const songs = userPlaylist.songs
        .map(songName => playlist.find(f => f.name === songName))
        .filter(f => f);

    if (songs.length > 0) {
        currentPlaylist = songs;
        currentPlaylistId = playlistId;
        currentIndex = 0;
        playTrack(0);
    } else {
        alert('歌单中的歌曲可能已被删除');
    }
}

// 获取选中的歌曲
function getSelectedSongs() {
    const checkboxes = filesList.querySelectorAll('.file-checkbox:checked');
    const songs = [];
    checkboxes.forEach(cb => {
        const index = parseInt(cb.dataset.index);
        if (playlist[index]) {
            songs.push(playlist[index].name);
        }
    });
    return songs;
}

// 更新多选按钮显示（顶部按钮 + 悬浮在播放条上方的操作条）
function updateAddToPlaylistBtn() {
    const selected = getSelectedSongs();
    const n = selected.length;
    addToPlaylistBtn.style.display = n > 0 ? 'inline-block' : 'none';
    addToPlaylistBtn.textContent = `添加到歌单 (${n})`;
    if (selectionBar) {
        selectionBar.classList.toggle('show', n > 0);
        if (selectionCount) selectionCount.textContent = `已选 ${n} 首`;
        if (selectionAddBtn) selectionAddBtn.textContent = `添加到歌单 (${n})`;
    }
}

// 渲染文件列表（带多选）
function renderFilesList() {
    if (playlist.length > 0) {
        filesList.innerHTML = playlist.map((file, index) => `
            <div class="file-item ${currentTrackName && file.name === currentTrackName ? 'active' : ''}" data-index="${index}" data-drag-key="${escapeAttr(file.name)}">
                <span class="drag-handle" title="拖动排序" aria-label="拖动排序">⋮⋮</span>
                <input type="checkbox" class="file-checkbox" data-index="${index}" onchange="updateAddToPlaylistBtn()">
                <div class="file-cover">
                    ${file.cover ? `<img src="${file.cover}" alt="封面" onerror="this.style.display='none'">` : '<span class="file-icon">🎵</span>'}
                </div>
                <div class="file-info">
                    <div class="file-details">
                        <div class="file-name" title="${escapeAttr(file.name.replace(/\.(mp3|m4a)$/i, ''))}">${escapeHtml(file.name.replace(/\.(mp3|m4a)$/i, ''))}</div>
                        <div class="file-size">${formatFileSize(file.size)} · ${formatDate(file.modified)}</div>
                    </div>
                </div>
                <div class="file-actions">
                    <button class="lyrics-btn${file.has_lyrics ? ' done' : ''}" onclick="event.stopPropagation(); generateLyrics('${file.name.replace(/'/g, "\\'")}', this)" title="获取歌词/字幕（网络搜索 + AI / ASR）">${file.has_lyrics ? '歌词 ✓' : '歌词'}</button>
                    <a href="${api(`/download/${encodeURIComponent(file.name)}`)}" onclick="event.stopPropagation()" download>下载</a>
                    <button class="share-btn" onclick="event.stopPropagation(); shareFile('${file.name.replace(/'/g, "\\'")}')">分享</button>
                    <button onclick="event.stopPropagation(); deleteFile('${file.name.replace(/'/g, "\\'")}')">删除</button>
                </div>
            </div>
        `).join('');

        selectAllCheckbox.checked = false;
        // 添加点击播放事件
        document.querySelectorAll('.file-item').forEach(item => {
            item.addEventListener('click', (e) => {
                if (e.target.type === 'checkbox' || e.target.closest('.drag-handle')) return;
                const index = parseInt(item.dataset.index);
                currentPlaylist = playlist;
                currentPlaylistId = null;
                playTrack(index);
            });
        });
    } else {
        filesList.innerHTML = '<div class="empty-state">暂无已下载文件</div>';
    }
    updateAddToPlaylistBtn();
}

// 全选功能
selectAllCheckbox.addEventListener('change', (e) => {
    const checkboxes = filesList.querySelectorAll('.file-checkbox');
    checkboxes.forEach(cb => {
        cb.checked = e.target.checked;
    });
    updateAddToPlaylistBtn();
});

// 创建歌单按钮
createPlaylistBtn.addEventListener('click', () => {
    const name = newPlaylistName.value;
    if (createPlaylist(name)) {
        newPlaylistName.value = '';
    }
});

// 底部悬浮操作条：添加 / 取消选择
selectionAddBtn.addEventListener('click', () => {
    if (addToPlaylistBtn.style.display !== 'none') addToPlaylistBtn.click();
});
selectionClearBtn.addEventListener('click', () => {
    selectAllCheckbox.checked = false;
    filesList.querySelectorAll('.file-checkbox').forEach(cb => { cb.checked = false; });
    updateAddToPlaylistBtn();
});

// 添加到歌单按钮 - 显示模态框
addToPlaylistBtn.addEventListener('click', () => {
    const songs = getSelectedSongs();
    if (songs.length === 0) {
        alert('请先选择歌曲');
        return;
    }
    if (userPlaylists.length === 0) {
        alert('请先创建歌单');
        return;
    }
    // 渲染歌单列表到模态框
    renderPlaylistModal();
    // 显示模态框
    playlistModal.classList.add('active');
});

// 渲染模态框中的歌单列表
function renderPlaylistModal() {
    if (userPlaylists.length === 0) {
        playlistModalList.innerHTML = '<div class="modal-empty">暂无歌单，请先创建</div>';
        return;
    }

    playlistModalList.innerHTML = userPlaylists.map(playlist => `
        <div class="modal-playlist-item" onclick="addToSelectedPlaylist('${playlist.id}')">
            <div class="modal-playlist-icon">🎵</div>
            <div class="modal-playlist-info">
                <div class="modal-playlist-name" title="${escapeAttr(playlist.name)}">${escapeHtml(playlist.name)}</div>
                <div class="modal-playlist-count">${playlist.songs.length} 首歌曲</div>
            </div>
        </div>
    `).join('');
}

// 添加到选中的歌单
window.addToSelectedPlaylist = function(playlistId) {
    const songs = getSelectedSongs();
    addSongsToPlaylist(playlistId, songs);

    // 关闭模态框
    playlistModal.classList.remove('active');

    // 清除选中
    selectAllCheckbox.checked = false;
    document.querySelectorAll('.file-checkbox').forEach(cb => cb.checked = false);
    updateAddToPlaylistBtn();
};

// 关闭模态框
closeModalBtn.addEventListener('click', () => {
    playlistModal.classList.remove('active');
});

// 点击遮罩关闭模态框
playlistModal.addEventListener('click', (e) => {
    if (e.target === playlistModal) {
        playlistModal.classList.remove('active');
    }
});

// 按 ESC 关闭模态框
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        if (playlistModal.classList.contains('active')) playlistModal.classList.remove('active');
        if (shareModal.classList.contains('active')) shareModal.classList.remove('active');
    }
});

// 格式化文件大小
function formatFileSize(bytes) {
    if (bytes === 0) return '0 B';
    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
}

// 格式化日期
function formatDate(timestamp) {
    const date = new Date(timestamp * 1000);
    return date.toLocaleDateString('zh-CN', {
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit'
    });
}

// 格式化时间
function formatTime(seconds) {
    if (isNaN(seconds)) return '0:00';
    const mins = Math.floor(seconds / 60);
    const secs = Math.floor(seconds % 60);
    return `${mins}:${secs.toString().padStart(2, '0')}`;
}

// 按最新曲库对齐当前播放列表与下标。
// 删除歌曲后列表会前移，若不按正在播放的文件名重定位下标，高亮会跳到下一首，
// 播完切歌时还会按旧下标再跳过一首。
function resyncCurrentPlaylist() {
    let list = null;
    if (currentPlaylistId) {
        const up = userPlaylists.find(p => p.id === currentPlaylistId);
        if (up) {
            list = up.songs.map(n => playlist.find(f => f.name === n)).filter(Boolean);
        } else {
            currentPlaylistId = null;
        }
    }
    if (!list) list = playlist;
    currentPlaylist = list;

    if (!currentTrackName) return;
    const idx = list.findIndex(f => f.name === currentTrackName);
    if (idx >= 0) {
        currentIndex = idx;
    } else if (currentIndex >= 0) {
        // 正在播放的文件本身被删除：音频继续播完，
        // 下标停在被删位置的前一项，结束后从该位置现在的那首歌接着播
        const deletedAt = Math.min(currentIndex, list.length);
        currentIndex = deletedAt - 1;
    }
}

// ===== 拖动排序（指针事件，鼠标/触屏通用）=====
function initDragSort(container, itemSelector, onReorder) {
    if (!container || container.dataset.dragSortBound) return;
    container.dataset.dragSortBound = '1';
    let dragEl = null, pointerId = null, startOrder = null, moved = false, lastY = 0;

    container.addEventListener('pointerdown', (e) => {
        const handle = e.target.closest('.drag-handle');
        if (!handle || !container.contains(handle)) return;
        const item = handle.closest(itemSelector);
        if (!item || !container.contains(item)) return;
        e.preventDefault();
        e.stopPropagation();
        dragEl = item;
        pointerId = e.pointerId;
        lastY = e.clientY;
        moved = false;
        // 以拖拽项的实际父容器为排序范围（歌单内歌曲的兄弟节点是各自 detail，而非整个 playlistList）
        startOrder = [...item.parentElement.children]
            .filter(el => el.matches(itemSelector))
            .map(el => el.dataset.dragKey);
        dragEl.classList.add('dragging');
        try { handle.setPointerCapture(pointerId); } catch (_) {}
        document.addEventListener('pointermove', onMove);
        document.addEventListener('pointerup', onUp);
        document.addEventListener('pointercancel', onUp);
    });

    function onMove(e) {
        if (!dragEl || (e.pointerId !== undefined && e.pointerId !== pointerId)) return;
        e.preventDefault();
        const y = e.clientY;
        if (Math.abs(y - lastY) > 1) moved = true;
        lastY = y;
        const parent = dragEl.parentElement;
        const items = [...parent.children].filter(el => el !== dragEl && el.matches(itemSelector));
        let target = null;
        for (const el of items) {
            const r = el.getBoundingClientRect();
            if (y < r.top + r.height / 2) { target = el; break; }
        }
        if (target) {
            if (dragEl.nextElementSibling !== target) parent.insertBefore(dragEl, target);
        } else if (items.length) {
            const last = items[items.length - 1];
            if (last.nextElementSibling !== dragEl) last.after(dragEl);
        }
        // 靠近视口上下边缘自动滚动
        if (y < 80) window.scrollBy(0, -14);
        else if (y > window.innerHeight - 80) window.scrollBy(0, 14);
    }

    function onUp(e) {
        if (!dragEl || (e && e.pointerId !== undefined && e.pointerId !== pointerId)) return;
        document.removeEventListener('pointermove', onMove);
        document.removeEventListener('pointerup', onUp);
        document.removeEventListener('pointercancel', onUp);
        const el = dragEl;
        dragEl = null;
        pointerId = null;
        el.classList.remove('dragging');
        const endOrder = [...el.parentElement.children]
            .filter(x => x.matches(itemSelector))
            .map(x => x.dataset.dragKey);
        // 拖动结束后吞掉随后的 click，避免误触播放
        if (moved) {
            const swallow = (ev) => { ev.stopPropagation(); ev.preventDefault(); };
            container.addEventListener('click', swallow, { capture: true, once: true });
            setTimeout(() => container.removeEventListener('click', swallow, { capture: true }), 350);
        }
        if (moved && startOrder && startOrder.join('\n') !== endOrder.join('\n')) {
            onReorder(endOrder, el);
        }
    }
}

// 保存曲库排序
async function saveLibraryOrder(names) {
    try {
        const resp = await fetch(api('/order'), {
            method: 'PUT',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: `songs=${encodeURIComponent(JSON.stringify(names))}`
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const byName = new Map(playlist.map(f => [f.name, f]));
        const next = names.map(n => byName.get(n)).filter(Boolean);
        playlist.forEach(f => { if (!names.includes(f.name)) next.push(f); });
        playlist = next;
        resyncCurrentPlaylist();
        renderFilesList();   // 重建 data-index 与事件绑定
    } catch (e) {
        console.error('保存曲库排序失败:', e);
        alert('保存排序失败，恢复原顺序');
        await loadFiles();
    }
}

// 保存歌单内排序
async function savePlaylistOrder(names, playlistId) {
    const up = userPlaylists.find(p => p.id === playlistId);
    if (!up) return;
    const prev = up.songs.slice();
    try {
        const resp = await fetch(api(`/playlists/${playlistId}/songs`), {
            method: 'PUT',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: `songs=${encodeURIComponent(JSON.stringify(names))}`
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        up.songs = (data.playlist && data.playlist.songs) ? data.playlist.songs : names;
        const detail = document.getElementById(`detail-${playlistId}`);
        if (detail) {
            detail.querySelectorAll('.playlist-song-item').forEach((it, i) => {
                it.dataset.songIndex = i;
            });
        }
        if (currentPlaylistId === playlistId) {
            resyncCurrentPlaylist();   // 正在播放该歌单时，下一首按新顺序走
        }
    } catch (e) {
        console.error('保存歌单排序失败:', e);
        up.songs = prev;
        alert('保存排序失败，恢复原顺序');
        await loadPlaylists();
    }
}

// 加载文件列表
async function loadFiles() {
    try {
        // 添加时间戳防止缓存
        const response = await fetch(api(`/files?t=${Date.now()}`));
        const data = await response.json();

        playlist = data.files || [];
        resyncCurrentPlaylist();

        const sub = document.getElementById('filesSubtitle');
        if (sub) sub.textContent = `已下载 ${playlist.length} 首音频`;
        const heroSub = document.getElementById('heroSub');
        if (heroSub) heroSub.textContent = `Bilibili 收藏 · 共 ${playlist.length} 首音频`;

        renderFilesList();
        // 文件加载完成后重新渲染歌单（显示歌曲）
        renderPlaylists();
    } catch (error) {
        console.error('加载文件列表失败:', error);
    }
}

// HTML 转义（用于文本节点）
function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

// 属性值转义：除 & < > 外还必须转义引号，
// 否则标题里的 "（B站标题很常见）会提前闭合 title="..."，导致提示被截断。
function escapeAttr(text) {
    return String(text ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// ========== 歌词功能 ==========

// 加载并展示歌词（纯文本，完整显示，不滚动不高亮）
async function loadLyrics(filename) {
    currentLyrics = '';
    lyricsSection.classList.remove('visible');
    lyricsContent.innerHTML = '';

    try {
        const resp = await fetch(api(`/lyrics/${encodeURIComponent(filename)}`));
        const data = await resp.json();
        if (data.lyrics) {
            currentLyrics = data.lyrics;
            renderLyrics();
            lyricsSection.classList.add('visible');
            if (!lyricsVisible) {
                lyricsContent.classList.add('collapsed');
                lyricsCollapseBtn.classList.add('collapsed');
            } else {
                lyricsContent.classList.remove('collapsed');
                lyricsCollapseBtn.classList.remove('collapsed');
            }
        }
    } catch (e) {
        console.error('加载歌词失败:', e);
    }
}

// 渲染歌词：完整展示 ASR 转写文本，按行显示
function renderLyrics() {
    const lines = currentLyrics.split('\n').filter(l => l.trim());
    lyricsContent.innerHTML = lines.map(l =>
        `<div class="lyric-line">${escapeHtml(l)}</div>`
    ).join('');
}

// 不再按时间高亮/滚动歌词
function updateLyrics() {}

// 展开/收起歌词
function toggleLyrics() {
    lyricsVisible = !lyricsVisible;
    lyricsContent.classList.toggle('collapsed', !lyricsVisible);
    lyricsCollapseBtn.classList.toggle('collapsed', !lyricsVisible);
    // 展开后不自动滚动，仅保留当前行高亮
}

// 清空当前歌曲的歌词
async function clearLyrics() {
    if (!currentTrackName) return;
    const title = currentTrackName.replace(/\.(mp3|m4a)$/i, '');
    if (!confirm(`清空「${title}」的歌词？`)) return;
    try {
        const resp = await fetch(api(`/lyrics/${encodeURIComponent(currentTrackName)}`), { method: 'DELETE' });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || '清空失败');
        currentLyrics = '';
        lyricsContent.innerHTML = '';
        lyricsSection.classList.remove('visible');
        await loadFiles();
        alert(data.removed ? '歌词已清空' : '这首歌没有歌词');
    } catch (e) {
        console.error('清空歌词失败:', e);
        alert('清空歌词失败: ' + e.message);
    }
}

// 手动触发 ASR 歌词转写
async function generateLyrics(filename, btn) {
    if (btn.disabled) return;
    btn.disabled = true;
    const original = btn.textContent;
    btn.textContent = '转写中...';

    try {
        const resp = await fetch(api(`/lyrics/generate/${encodeURIComponent(filename)}`), {
            method: 'POST'
        });
        const data = await resp.json();
        if (data.success) {
            btn.textContent = '✓';
            btn.classList.add('done');
            // 刷新文件列表以更新歌词状态
            await loadFiles();
            // 如果是当前播放歌曲（或还没选歌），直接刷新并打开歌词面板，无需手动刷新
            if (filename === currentTrackName || !currentTrackName) {
                lyricsVisible = true;
                lyricsContent.classList.remove('collapsed');
                lyricsCollapseBtn.classList.remove('collapsed');
                await loadLyrics(filename);
            }
        } else {
            alert(data.message || '转写失败');
            btn.textContent = original;
            btn.disabled = false;
        }
    } catch (e) {
        console.error('歌词转写失败:', e);
        alert('转写失败，请重试');
        btn.textContent = original;
        btn.disabled = false;
    }
}

// 删除文件
async function deleteFile(filename) {
    if (!confirm(`确定要删除 "${filename}" 吗？`)) {
        return;
    }

    try {
        const response = await fetch(api(`/files/${encodeURIComponent(filename)}`), {
            method: 'DELETE'
        });

        if (!response.ok) {
            const data = await response.json();
            alert(data.detail || '删除失败');
        }

    } catch (error) {
        console.error('删除文件失败:', error);
        alert('删除失败: ' + error.message);
    }

    // 不管成功失败，都刷新列表
    setTimeout(async () => {
        await loadFiles();
    }, 200);
}

// 播放指定曲目
function playTrack(index) {
    if (index < 0 || index >= currentPlaylist.length) return;

    currentIndex = index;
    const file = currentPlaylist[index];
    currentTrackName = file.name;
    pendingSeek = null;
    // 换歌时立即给出加载反馈，等待 canplay/playing 事件解除
    setBuffering(true);
    const audioSrc = `/download/${encodeURIComponent(file.name)}`;

    audioPlayer.src = audioSrc;
    applyPlaybackRate();
    const displayName = file.name.replace(/\.(mp3|m4a)$/i, '');
    playerTitle.textContent = displayName;
    playerTitle.title = displayName;   // 标题过长省略号截断，悬停显示全名

    // 加载歌词
    loadLyrics(file.name);

    // 更新封面
    if (file.cover) {
        vinylRecord.innerHTML = `<img src="${file.cover}" alt="封面" onerror="this.innerHTML='<div class=\\'vinyl-cover-default\\'><svg viewBox=\\'0 0 24 24\\' fill=\\'currentColor\\'><path d=\\'M12 3v10.55c-.59-.34-1.27-.55-2-.55-2.21 0-4 1.79-4 4s1.79 4 4 4 4-1.79 4-4V7h4V3h-6z\\'/></svg></div>'">`;
        playerSection.style.setProperty('--cover', `url("${String(file.cover).replace(/"/g, '%22')}")`);
    } else {
        vinylRecord.innerHTML = '<div class="vinyl-cover-default"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 3v10.55c-.59-.34-1.27-.55-2-.55-2.21 0-4 1.79-4 4s1.79 4 4 4 4-1.79 4-4V7h4V3h-6z"/></svg></div>';
        playerSection.style.setProperty('--cover', 'none');
    }

    // 高亮当前播放（按文件名匹配，歌单播放时下标与曲库列表不一致）
    document.querySelectorAll('.file-item').forEach(item => {
        const i = parseInt(item.dataset.index);
        item.classList.toggle('active', playlist[i] && playlist[i].name === file.name);
    });
    progressBar.value = 0;
    updateRangeFill(progressBar);

    audioPlayer.play().then(() => {
        updatePlayState(true);
    }).catch(err => {
        console.error('播放失败:', err);
    });
}

// 播放/暂停
function togglePlay() {
    if (currentPlaylist.length === 0) return;

    if (currentIndex === -1) {
        playTrack(0);
        return;
    }

    if (isPlaying) {
        audioPlayer.pause();
    } else {
        audioPlayer.play();
    }
}

// 播放模式 UI 与切换
function applyPlayModeUI() {
    const m = PLAY_MODES.find(x => x.id === playMode) || PLAY_MODES[0];
    playModeBtn.dataset.mode = playMode;
    playModeLabel.textContent = m.label;
    playModeBtn.title = '播放模式：' + m.title + '（点击切换）';
    playModeBtn.setAttribute('aria-label', '播放模式：' + m.title + '，点击切换');
}

function cyclePlayMode() {
    const idx = PLAY_MODES.findIndex(m => m.id === playMode);
    playMode = PLAY_MODES[(idx + 1) % PLAY_MODES.length].id;
    localStorage.setItem('music_play_mode', playMode);
    applyPlayModeUI();
}

// 随机选一首（避免立刻重复当前曲目）
function pickRandomIndex() {
    if (currentPlaylist.length <= 1) return currentIndex >= 0 ? currentIndex : 0;
    let n = currentIndex;
    while (n === currentIndex) {
        n = Math.floor(Math.random() * currentPlaylist.length);
    }
    return n;
}

// 上一曲
function prevTrack() {
    if (currentPlaylist.length === 0) return;
    if (playMode === 'shuffle') {
        playTrack(pickRandomIndex());
        return;
    }
    const newIndex = currentIndex <= 0 ? currentPlaylist.length - 1 : currentIndex - 1;
    playTrack(newIndex);
}

// 下一曲
function nextTrack() {
    if (currentPlaylist.length === 0) return;
    if (playMode === 'shuffle') {
        playTrack(pickRandomIndex());
        return;
    }
    const newIndex = currentIndex >= currentPlaylist.length - 1 ? 0 : currentIndex + 1;
    playTrack(newIndex);
}

// 倍速播放
function applyPlaybackRate() {
    const rate = parseFloat(playbackRateSel.value) || 1;
    audioPlayer.defaultPlaybackRate = rate;
    audioPlayer.playbackRate = rate;
    try { audioPlayer.preservesPitch = true; } catch (_) {}
    localStorage.setItem('music_play_rate', String(rate));
}

// 更新播放状态
function updatePlayState(playing) {
    isPlaying = playing;
    playBtn.classList.toggle('playing', playing);
    playBtn.setAttribute('aria-label', playing ? '暂停' : '播放');
    vinylRecord.classList.toggle('playing', playing);
    if (!isBuffering) {
        setPlayerStatus(currentTrackName ? (playing ? '正在播放' : '已暂停') : PLAYER_IDLE_TEXT);
    }
}

// ===== 播放器状态提示（缓冲中 / 正在播放 / 已暂停）=====
const PLAYER_IDLE_TEXT = '从曲库选一首开始播放';
let isBuffering = false;

function setPlayerStatus(text) {
    if (playerArtist) playerArtist.textContent = text;
}

function setBuffering(on) {
    isBuffering = !!on;
    playerSection.classList.toggle('buffering', isBuffering);
    if (isBuffering) {
        setPlayerStatus('缓冲中…');
    } else {
        setPlayerStatus(currentTrackName ? (isPlaying ? '正在播放' : '已暂停') : PLAYER_IDLE_TEXT);
    }
}

audioPlayer.addEventListener('waiting', () => setBuffering(true));
audioPlayer.addEventListener('playing', () => setBuffering(false));
audioPlayer.addEventListener('canplay', () => { if (isBuffering && !audioPlayer.seeking) setBuffering(false); });
audioPlayer.addEventListener('error', () => { pendingSeek = null; setBuffering(false); });

// 根据 range 当前值刷新已填充轨道（CSS 变量 --val）
function updateRangeFill(el) {
    const min = Number(el.min || 0);
    const max = Number(el.max || 100);
    const val = Number(el.value || 0);
    const pct = max > min ? ((val - min) / (max - min)) * 100 : 0;
    el.style.setProperty('--val', Math.max(0, Math.min(100, pct)).toFixed(2) + '%');
}

// 音频事件监听
audioPlayer.addEventListener('play', () => updatePlayState(true));
audioPlayer.addEventListener('pause', () => updatePlayState(false));
audioPlayer.addEventListener('ended', () => {
    if (currentPlaylist.length === 0) return;
    if (playMode === 'single') {
        audioPlayer.currentTime = 0;
        audioPlayer.play().catch(() => {});
        return;
    }
    if (playMode === 'shuffle') {
        playTrack(pickRandomIndex());
        return;
    }
    if (playMode === 'order') {
        if (currentIndex >= currentPlaylist.length - 1) {
            updatePlayState(false);
            return;
        }
        playTrack(currentIndex + 1);
        return;
    }
    // repeat：列表循环
    nextTrack();
});

// 加载元数据
audioPlayer.addEventListener('loadedmetadata', () => {
    totalTimeEl.textContent = formatTime(audioPlayer.duration);
    progressBar.max = Math.floor(audioPlayer.duration);
    updateRangeFill(progressBar);
});

// 更新进度
let isDragging = false;
let wasPlayingBeforeDrag = false;

audioPlayer.addEventListener('timeupdate', () => {
    // 拖动中或 seek 尚未完成时不让旧的 currentTime 把进度条弹回去
    if (!isDragging && pendingSeek == null) {
        const current = audioPlayer.currentTime;
        currentTimeEl.textContent = formatTime(current);
        progressBar.value = current;
        updateRangeFill(progressBar);
    }
    updateLyrics();
});

// 跳转完成后再恢复进度条跟随，并显示实际落点
audioPlayer.addEventListener('seeked', () => {
    pendingSeek = null;
    const current = audioPlayer.currentTime;
    currentTimeEl.textContent = formatTime(current);
    progressBar.value = current;
    updateRangeFill(progressBar);
});

// 进度条 - 拖动时只更新显示，松手才真正跳转
function commitSeek() {
    isDragging = false;
    const newTime = parseFloat(progressBar.value);
    if (isNaN(newTime)) return;
    currentTimeEl.textContent = formatTime(newTime);
    updateRangeFill(progressBar);
    // 点位没变时浏览器不会触发 seeked，不能挂起等待
    if (Math.abs(newTime - audioPlayer.currentTime) < 0.05) return;
    pendingSeek = newTime;
    audioPlayer.currentTime = newTime;
    if (isPlaying) setBuffering(true);   // 等待 seeked/playing 解除
    // 兜底：极端情况下 seeked 未触发，避免进度条永久停止跟随
    setTimeout(() => { if (pendingSeek === newTime) pendingSeek = null; }, 3000);
}

progressBar.addEventListener('mousedown', () => {
    isDragging = true;
});

progressBar.addEventListener('input', () => {
    const newTime = parseFloat(progressBar.value);
    currentTimeEl.textContent = formatTime(newTime);
    updateRangeFill(progressBar);
});

// change 覆盖鼠标松开、键盘方向键、触屏抬起
progressBar.addEventListener('change', commitSeek);

progressBar.addEventListener('mouseup', () => {
    if (isDragging) commitSeek();
});

progressBar.addEventListener('mouseleave', () => {
    if (isDragging) commitSeek();
});

// 音量控制
audioPlayer.volume = volumeBar.value / 100;
updateRangeFill(volumeBar);
volumeBar.addEventListener('input', () => {
    audioPlayer.volume = volumeBar.value / 100;
    updateRangeFill(volumeBar);
});

// 绑定播放器按钮事件
playBtn.addEventListener('click', togglePlay);
prevBtn.addEventListener('click', prevTrack);
nextBtn.addEventListener('click', nextTrack);
playModeBtn.addEventListener('click', cyclePlayMode);
playbackRateSel.addEventListener('change', applyPlaybackRate);

// 初始化播放模式与上次保存的倍速
applyPlayModeUI();
const savedRate = parseFloat(localStorage.getItem('music_play_rate') || '1');
if ([...playbackRateSel.options].some(o => parseFloat(o.value) === savedRate)) {
    playbackRateSel.value = String(savedRate);
}
applyPlaybackRate();

// 提交下载
downloadForm.addEventListener('submit', async (e) => {
    e.preventDefault();

    const url = urlInput.value.trim();
    if (!url) {
        alert('请输入视频链接');
        return;
    }

    hideAllContainers();
    setButtonLoading(true);

    try {
        // 启动下载任务（后端立即返回 task_id，进度在下方任务列表轮询展示）
        const response = await fetch(api('/download'), {
            method: 'POST',
            headers: {
                'Content-Type': 'application/x-www-form-urlencoded',
            },
            body: `url=${encodeURIComponent(url)}`
        });

        const data = await response.json();
        if (!response.ok) {
            throw new Error(data.detail || '启动下载失败');
        }
        urlInput.value = '';
        await refreshTasks();
    } catch (error) {
        showError(error.message);
    } finally {
        setButtonLoading(false);
    }
});

// ===== 下载任务中心：排队 / 下载中 / 转换中 / 已完成 / 失败可重试 =====
let taskCache = [];
let taskRenderSig = '';
const taskCompletedSeen = new Set();
let taskPollTimer = null;
let tasksInitialized = false;

const TASK_STATUS_LABEL = {
    pending: '排队中',
    downloading: '下载中',
    converting: '转换中',
    complete: '已完成',
    error: '下载失败',
};

function taskDisplayName(t) {
    if (t.title) return t.title;
    if (t.filename) return String(t.filename).replace(/\.(mp3|m4a)$/i, '');
    if (t.url) return String(t.url).replace(/^https?:\/\/(www\.)?/i, '');
    return '下载任务';
}

function renderTaskList() {
    if (!taskCenterEl || !taskListEl) return;
    const tasks = taskCache;
    taskCenterEl.style.display = tasks.length ? 'block' : 'none';
    if (!tasks.length) {
        taskListEl.innerHTML = '';
        taskRenderSig = '';
        return;
    }
    const sig = JSON.stringify(tasks.map(t => [t.id, t.status, t.progress, t.message, t.title, t.filename, t.error, t.queue_position]));
    if (sig === taskRenderSig) return;
    taskRenderSig = sig;
    taskListEl.innerHTML = tasks.map(t => {
        const st = t.status || 'pending';
        const active = st === 'downloading' || st === 'converting';
        const pending = st === 'pending';
        const done = st === 'complete';
        const failed = st === 'error';
        let statusText = TASK_STATUS_LABEL[st] || st;
        if (pending && t.queue_position > 1) statusText += ` · 第 ${t.queue_position} 位`;
        const pct = Math.max(0, Math.min(100, Math.round(t.progress || 0)));
        const nameRaw = taskDisplayName(t);
        const name = escapeHtml(nameRaw);
        let actions = '';
        if (failed && t.url) {
            actions += `<button type="button" class="task-btn retry" data-retry="${escapeAttr(t.id)}">重试</button>`;
        }
        if (done && t.filename) {
            actions += `<a class="task-btn" href="${api('/download/' + encodeURIComponent(t.filename))}" download="${escapeAttr(t.filename)}">保存</a>`;
        }
        if (done || failed) {
            actions += `<button type="button" class="task-btn dismiss" data-dismiss="${escapeAttr(t.id)}" title="清除记录">✕</button>`;
        }
        let sub = '';
        if (failed) {
            sub = `<div class="task-sub err" title="${escapeAttr(t.error || t.message || '')}">${escapeHtml(t.error || t.message || '未知错误')}</div>`;
        } else if (active || pending) {
            sub = `<div class="task-sub" title="${escapeAttr(t.message || '')}">${escapeHtml(t.message || (active ? '处理中…' : '等待开始'))}</div>`;
        }
        return `<div class="task-item ${st}">
            <div class="task-top">
                <span class="task-status">${statusText}</span>
                ${active ? `<span class="task-pct">${pct}%</span>` : ''}
                <div class="task-actions">${actions}</div>
            </div>
            <div class="task-name" title="${escapeAttr(nameRaw)}">${name}</div>
            ${sub}
            ${(active || pending) ? `<div class="task-bar"><div class="task-bar-fill" style="width:${pending ? 4 : pct}%"></div></div>` : ''}
        </div>`;
    }).join('');
}

async function refreshTasks() {
    try {
        const resp = await fetch(api('/progress'));
        if (!resp.ok) return;
        const data = await resp.json();
        const tasks = data.tasks || [];
        let completedNew = false;
        for (const t of tasks) {
            if (t.status === 'complete' && !taskCompletedSeen.has(t.id)) {
                taskCompletedSeen.add(t.id);
                if (tasksInitialized) completedNew = true;
            }
        }
        tasksInitialized = true;
        taskCache = tasks;
        renderTaskList();
        if (completedNew) await loadFiles();
    } catch (e) {
        // 轮询失败忽略，下一次重试
    }
}

async function retryTask(taskId) {
    const task = taskCache.find(t => t.id === taskId);
    if (!task || !task.url) return;
    try {
        const resp = await fetch(api('/download'), {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: `url=${encodeURIComponent(task.url)}`
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || '重试失败');
        // 清除旧的失败记录，避免重复
        try { await fetch(api(`/progress/${encodeURIComponent(taskId)}`), { method: 'DELETE' }); } catch (_) {}
        taskCache = taskCache.filter(t => t.id !== taskId);
        await refreshTasks();
    } catch (e) {
        alert('重试失败: ' + e.message);
    }
}

async function dismissTask(taskId) {
    try {
        await fetch(api(`/progress/${encodeURIComponent(taskId)}`), { method: 'DELETE' });
        taskCache = taskCache.filter(t => t.id !== taskId);
        taskRenderSig = '';
        renderTaskList();
        await refreshTasks();
    } catch (_) {}
}

if (taskListEl) {
    taskListEl.addEventListener('click', (e) => {
        const retryBtn = e.target.closest('[data-retry]');
        if (retryBtn) { retryTask(retryBtn.dataset.retry); return; }
        const dismissBtn = e.target.closest('[data-dismiss]');
        if (dismissBtn) { dismissTask(dismissBtn.dataset.dismiss); }
    });
}
if (clearDoneTasksBtn) {
    clearDoneTasksBtn.addEventListener('click', async () => {
        const finished = taskCache.filter(t => t.status === 'complete' || t.status === 'error');
        for (const t of finished) {
            try { await fetch(api(`/progress/${encodeURIComponent(t.id)}`), { method: 'DELETE' }); } catch (_) {}
        }
        await refreshTasks();
    });
}

function startTaskPolling() {
    refreshTasks();
    if (taskPollTimer) return;
    taskPollTimer = setInterval(() => {
        if (!document.hidden) refreshTasks();
    }, 2000);
}

// 开始监听进度
function startProgressListener(taskId) {
    // 关闭之前的连接
    if (eventSource) {
        eventSource.close();
        eventSource = null;
    }

    // 创建 SSE 连接
    eventSource = new EventSource(api(`/progress/${taskId}`));

    eventSource.onmessage = (event) => {
        try {
            const data = JSON.parse(event.data);

            // 更新进度
            progressText.textContent = data.message || '处理中...';
            progressPercent.textContent = `${Math.round(data.progress)}%`;
            progressFill.style.width = `${data.progress}%`;

            if (data.status === 'complete') {
                // 下载完成
                eventSource.close();
                eventSource = null;

                if (data.filename) {
                    showResult(data.filename);
                }

                setButtonLoading(false);
                loadFiles();

            } else if (data.status === 'error') {
                // 下载失败
                eventSource.close();
                eventSource = null;

                showError(data.message || data.error || '下载失败');
                setButtonLoading(false);
            }

        } catch (error) {
            console.error('解析进度数据失败:', error);
        }
    };

    eventSource.onerror = (error) => {
        console.error('SSE 连接错误:', error);
        eventSource.close();
        eventSource = null;
        setButtonLoading(false);
    };
}

// UI 辅助函数
function hideAllContainers() {
    progressContainer.style.display = 'none';
    resultContainer.style.display = 'none';
    errorContainer.style.display = 'none';
}

function showProgress() {
    progressContainer.style.display = 'block';
}

function showResult(filename) {
    progressContainer.style.display = 'none';
    resultContainer.style.display = 'block';
    successText.textContent = '下载完成!';
    downloadLink.href = `/download/${encodeURIComponent(filename)}`;
    downloadLink.download = filename;
}

function showError(message) {
    progressContainer.style.display = 'none';
    resultContainer.style.display = 'none';
    errorContainer.style.display = 'block';
    errorText.textContent = message;
}

function setButtonLoading(loading) {
    downloadBtn.disabled = loading;
    if (loading) {
        btnText.style.display = 'none';
        btnLoading.style.display = 'inline';
    } else {
        btnText.style.display = 'inline';
        btnLoading.style.display = 'none';
    }
}

// 暴露给全局作用域
// 分享歌曲：生成公开单曲链接并展示复制弹窗（默认 7 天，可勾选永久有效）
async function generateShareForCurrent() {
    if (!shareCurrentFilename) return;
    const filename = shareCurrentFilename;
    const permanent = sharePermanent.checked;
    const seq = ++shareReqSeq;
    copyShareLinkBtn.disabled = true;
    shareLinkInput.value = '生成中…';
    shareExpiry.textContent = '';
    try {
        const resp = await fetch(api('/api/share'), {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: `filename=${encodeURIComponent(filename)}&permanent=${permanent ? 'true' : 'false'}`
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || '生成分享链接失败');
        if (seq !== shareReqSeq || filename !== shareCurrentFilename) return;
        const url = window.location.origin + BASE_PATH + '/share/' + data.token;
        shareLinkInput.value = url;
        openShareLink.href = url;
        if (data.permanent) {
            shareExpiry.textContent = '有效期：永久有效';
            shareTip.textContent = '永久有效 · 打开链接即可直接播放这首歌';
        } else {
            let until = '';
            if (data.expiresAt) {
                const d = new Date(data.expiresAt * 1000);
                const p = n => String(n).padStart(2, '0');
                until = `（至 ${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}）`;
            }
            shareExpiry.textContent = `有效期：7 天${until}`;
            shareTip.textContent = '7 天内有效 · 打开链接即可直接播放这首歌';
        }
        copyShareLinkBtn.textContent = '复制';
        copyShareLinkBtn.disabled = false;
        shareLinkInput.focus();
        shareLinkInput.select();
        try {
            await navigator.clipboard.writeText(url);
            copyShareLinkBtn.textContent = '已复制';
        } catch (_) {}
    } catch (e) {
        if (seq !== shareReqSeq) return;
        shareLinkInput.value = '';
        shareTip.textContent = '生成失败：' + e.message;
        copyShareLinkBtn.textContent = '复制';
        copyShareLinkBtn.disabled = false;
    }
}

async function shareFile(filename) {
    shareCurrentFilename = filename;
    sharePermanent.checked = false;
    shareReqSeq++;
    shareTrackName.textContent = filename.replace(/\.(mp3|m4a)$/i, '');
    shareLinkInput.value = '';
    copyShareLinkBtn.textContent = '复制';
    shareTip.textContent = '打开链接即可在页面直接播放这首歌';
    shareExpiry.textContent = '';
    shareModal.classList.add('active');
    await generateShareForCurrent();
}

sharePermanent.addEventListener('change', () => { generateShareForCurrent(); });

copyShareLinkBtn.addEventListener('click', async () => {
    shareLinkInput.select();
    try {
        await navigator.clipboard.writeText(shareLinkInput.value);
    } catch (_) {
        try { document.execCommand('copy'); } catch (e) {}
    }
    copyShareLinkBtn.textContent = '已复制';
    setTimeout(() => { copyShareLinkBtn.textContent = '复制'; }, 1500);
});
closeShareModalBtn.addEventListener('click', () => shareModal.classList.remove('active'));
shareModal.addEventListener('click', (e) => {
    if (e.target === shareModal) shareModal.classList.remove('active');
});

window.shareFile = shareFile;
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && searchResults.classList.contains('has-content')) resetSearchUI();
});

window.deleteFile = deleteFile;
window.clearLyrics = clearLyrics;
window.deletePlaylist = deletePlaylist;
window.renamePlaylist = renamePlaylist;
window.playPlaylist = playPlaylist;
window.togglePlaylistSection = togglePlaylistSection;
window.togglePlaylistDetail = togglePlaylistDetail;
window.playPlaylistSong = playPlaylistSong;
window.removeSongFromPlaylist = removeSongFromPlaylist;
window.toggleFilesSection = toggleFilesSection;
window.toggleLyrics = toggleLyrics;

// 歌单区域展开/收起
let playlistExpanded = true;
function togglePlaylistSection() {
    const content = document.getElementById('playlistContent');
    const toggle = document.getElementById('playlistToggle');
    playlistExpanded = !playlistExpanded;
    if (playlistExpanded) {
        content.style.display = 'flex';
        toggle.style.transform = 'rotate(0deg)';
    } else {
        content.style.display = 'none';
        toggle.style.transform = 'rotate(-90deg)';
    }
}

// 文件列表展开/收起
let filesExpanded = true;
function toggleFilesSection() {
    const content = document.getElementById('filesContent');
    const toggle = document.getElementById('filesToggle');
    filesExpanded = !filesExpanded;
    if (filesExpanded) {
        content.style.display = 'flex';
        toggle.style.transform = 'rotate(0deg)';
    } else {
        content.style.display = 'none';
        toggle.style.transform = 'rotate(-90deg)';
    }
}

// 页面加载完成后初始化
document.addEventListener('DOMContentLoaded', () => {
    loadFiles();
    loadPlaylists();
    renderPlaylists();
    startTaskPolling();

    // 拖动排序：曲库 + 歌单内歌曲
    initDragSort(filesList, '.file-item', (names) => saveLibraryOrder(names));
    initDragSort(playlistList, '.playlist-song-item', (names, el) => {
        if (el && el.dataset.playlistId) savePlaylistOrder(names, el.dataset.playlistId);
    });

    // 歌单事件委托（处理歌曲点击和删除）
    playlistList.addEventListener('click', (e) => {
        // 处理歌曲点击播放
        const songItem = e.target.closest('.playlist-song-item');
        if (songItem && !e.target.closest('.song-remove') && !e.target.closest('.drag-handle')) {
            const playlistId = songItem.dataset.playlistId;
            const songIndex = parseInt(songItem.dataset.songIndex);
            playPlaylistSong(playlistId, songIndex);
        }

        // 处理删除按钮
        const removeBtn = e.target.closest('.song-remove');
        if (removeBtn) {
            const playlistId = removeBtn.dataset.playlistId;
            const songName = removeBtn.dataset.songName;
            removeSongFromPlaylist(playlistId, songName);
        }
    });
});

// ========== 搜索功能 ==========

// 搜视频 / 搜作者：两个按钮各自直接触发对应模式的搜索，无需先切换
searchModeButtons.forEach(btn => {
    btn.addEventListener('click', () => {
        searchMode = btn.dataset.mode;
        performSearch();
    });
});

// 回车：沿用当前高亮按钮的模式
searchInput.addEventListener('keypress', (e) => {
    if (e.key === 'Enter') {
        performSearch();
    }
});

// 翻页状态：
//   搜视频 -> searchPages 表示"后端一次合并几页"（累加式）
//   搜作者 -> searchAuthorPage 表示"当前是第几页"（每次只请求一页）
const SEARCH_PAGE_SIZE = 20;   // 作者搜索每页条数
const AUTHOR_MAX_PAGE = 30;    // 作者搜索最多翻到第几页
let searchPages = 3;           // 搜视频：后端每次合并的页数
let searchAuthorPage = 1;      // 搜作者：当前页码

searchLoadMore.addEventListener('click', () => {
    if (searchLoading || !searchKeyword) return;
    if (searchMode === 'author') {
        if (searchAuthorPage >= AUTHOR_MAX_PAGE) return;
        searchAuthorPage += 1;
    } else {
        if (searchPages >= 6) return;
        searchPages = Math.min(6, searchPages + 2);  // 每次多翻 2 页（封顶 6 页）
    }
    searchLoadMore.textContent = '加载中...';
    loadMoreResults();
});

async function loadMoreResults() {
    searchLoading = true;
    const seq = searchRequestSeq;
    searchLoadMore.classList.add('loading');
    searchLoadMore.disabled = true;
    try {
        const cursor = (searchMode === 'author') ? searchAuthorPage : searchPages;
        const data = await fetchSearchPage(searchKeyword, cursor);
        if (seq !== searchRequestSeq) return;
        const results = data.results || [];
        searchHasMore = !!data.has_more;
        // 用 bvid 去重后再追加
        const fresh = results.filter(r => {
            if (!r.bvid) return true;
            if (searchSeenBvids.has(r.bvid)) return false;
            searchSeenBvids.add(r.bvid);
            return true;
        });
        renderSearchResults(fresh, true);
        updateLoadMore();
    } catch (error) {
        if (seq !== searchRequestSeq) return;
        console.error('加载更多失败:', error);
        searchLoadMore.textContent = '加载失败，点击重试';
    } finally {
        if (seq === searchRequestSeq) {
            searchLoading = false;
            searchLoadMore.classList.remove('loading');
            searchLoadMore.disabled = false;
        }
    }
}

async function fetchSearchPage(keyword, pagesOrPage) {
    const params = new URLSearchParams();
    if (searchMode === 'author') {
        // 作者搜索按页加载：一次只取一页，避免一次翻太多触发 B 站 412 风控
        params.set('name', keyword);
        params.set('page', String(pagesOrPage));
        params.set('page_size', String(SEARCH_PAGE_SIZE));
    } else {
        params.set('keyword', keyword);
        params.set('pages', String(pagesOrPage));
    }
    const endpoint = searchMode === 'author' ? '/author' : '/search';
    const response = await fetch(api(`${endpoint}?${params.toString()}`));
    return response.json();
}

// 取消搜索 / 收起搜索结果
function resetSearchUI() {
    searchRequestSeq++;
    searchInput.value = '';
    searchKeyword = '';
    searchLoading = false;
    searchHasMore = false;
    searchSeenBvids = new Set();
    searchResults.innerHTML = '';
    searchResults.style.display = 'none';
    searchResults.classList.remove('has-content');
    searchLoadMore.style.display = 'none';
    searchLoadMore.classList.remove('loading');
    searchLoadMore.disabled = false;
    updateSearchClearBtn();
}

function updateSearchClearBtn() {
    const show = !!(searchInput.value || '').trim() || searchResults.classList.contains('has-content');
    searchClearBtn.style.display = show ? 'inline-block' : 'none';
}

searchInput.addEventListener('input', updateSearchClearBtn);
searchInput.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        resetSearchUI();
        searchInput.blur();
    }
});
searchClearBtn.addEventListener('click', () => {
    resetSearchUI();
    searchInput.focus();
});

// 执行搜索
async function performSearch() {
    const keyword = searchInput.value.trim();

    // 高亮当前模式按钮 + 同步输入框提示，让"按了哪个按钮"始终可见
    searchModeButtons.forEach(b => b.classList.toggle('active', b.dataset.mode === searchMode));
    searchInput.placeholder = SEARCH_PLACEHOLDERS[searchMode] || SEARCH_PLACEHOLDERS.video;

    if (!keyword) {
        alert(searchMode === 'author' ? '请输入作者名' : '请输入搜索关键词');
        return;
    }
    if (searchLoading) return;

    searchLoading = true;
    const seq = ++searchRequestSeq;
    // 重置状态
    searchKeyword = keyword;
    searchPages = 3;
    searchAuthorPage = 1;
    searchHasMore = false;
    searchSeenBvids = new Set();
    const loadingText = (searchMode === 'author')
        ? '搜索中...'
        : '搜索中（合并 3 页约 50 条）...';
    searchResults.innerHTML = `<div class="search-loading">${loadingText}</div>`;
    searchResults.style.display = 'block';
    searchResults.classList.add('has-content');
    searchLoadMore.style.display = 'none';
    searchLoadMore.textContent = '看更多结果';
    updateSearchClearBtn();

    try {
        const cursor = (searchMode === 'author') ? searchAuthorPage : searchPages;
        const data = await fetchSearchPage(keyword, cursor);
        if (seq !== searchRequestSeq) return;
        const results = (data.results || []).filter(r => {
            if (!r.bvid) return true;
            if (searchSeenBvids.has(r.bvid)) return false;
            searchSeenBvids.add(r.bvid);
            return true;
        });
        searchHasMore = !!data.has_more;

        if (results.length > 0) {
            renderSearchResults(results, false);
            // 作者搜索在未配置登录态时走关键词回退，结果必然不完整，如实告知用户
            if (searchMode === 'author' && data.partial) {
                const tip = document.createElement('div');
                tip.className = 'search-partial-tip';
                tip.textContent = data.sessdata_expired
                    ? `仅显示搜索结果中匹配到的 ${results.length} 条：B 站登录态已过期（SESSDATA 失效），更新 .env 中的 BILI_SESSDATA 并重启服务后可获取完整作品列表`
                    : `仅显示搜索结果中匹配到的 ${results.length} 条，该 UP 主可能还有更多作品（B 站未开放无登录的作品列表接口）`;
                searchResults.insertBefore(tip, searchResults.firstChild);
            }
        } else {
            const emptyText = data.message
                ? escapeHtml(data.message)
                : (searchMode === 'author' ? '未找到该作者的作品' : '未找到相关视频');
            searchResults.innerHTML = `<div class="search-empty">${emptyText}</div>`;
        }
        updateLoadMore();
    } catch (error) {
        if (seq !== searchRequestSeq) return;
        console.error('搜索失败:', error);
        searchResults.innerHTML = '<div class="search-empty">搜索失败，请重试</div>';
        searchLoadMore.style.display = 'none';
    } finally {
        if (seq === searchRequestSeq) {
            searchLoading = false;
            updateSearchClearBtn();
        }
    }
}

function updateLoadMore() {
    if (searchMode === 'author') {
        if (searchHasMore && searchAuthorPage < AUTHOR_MAX_PAGE) {
            searchLoadMore.textContent = `加载更多（已显示 ${searchSeenBvids.size} 条）`;
            searchLoadMore.style.display = 'block';
        } else {
            searchLoadMore.textContent = '已加载全部';
            searchLoadMore.style.display = 'none';
        }
        return;
    }
    if (searchHasMore && searchPages < 6) {
        searchLoadMore.textContent = '看更多结果';
        searchLoadMore.style.display = 'block';
    } else {
        searchLoadMore.textContent = '已是当前能拉到的最多';
        searchLoadMore.style.display = 'none';
    }
}

// 渲染搜索结果
function renderSearchResults(results, append = false) {
    if (!append) {
        searchResults.innerHTML = '';
    }
    const html = results.map(item => {
        const cleanTitle = item.title ? item.title.replace(/<[^>]*>/g, '') : '无标题';
        const coverUrl = item.pic ? (item.pic.startsWith('http') ? item.pic : `https:${item.pic}`) : '';
        const bvid = item.bvid || '';

        return `
            <div class="search-item" data-url="${escapeAttr(item.url)}" data-bvid="${escapeAttr(bvid)}">
                <img class="search-item-cover" src="${coverUrl}" alt="封面" onerror="this.style.display='none'">
                <div class="search-item-info">
                    <div class="search-item-title" title="${escapeAttr(cleanTitle)}">${escapeHtml(cleanTitle)}</div>
                    <div class="search-item-author">${escapeHtml(item.author || '未知作者')}</div>
                </div>
                <div class="search-item-actions">
                    <button class="search-item-expand" title="展开分集">▶</button>
                </div>
                <div class="search-parts" style="display:none;"></div>
            </div>
        `;
    }).join('');

    searchResults.insertAdjacentHTML('beforeend', html);
    searchResults.classList.add('has-content');

    // 事件委托：处理所有搜索结果内的按钮
    searchResults.querySelectorAll('.search-item:not([data-bound])').forEach(item => {
        item.setAttribute('data-bound', '1');

        // 展开分集按钮
        const expandBtn = item.querySelector('.search-item-expand');
        if (expandBtn) {
            expandBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                toggleParts(expandBtn);
            });
        }

        // 点击整行也可以下载（P1 默认）
        item.addEventListener('click', () => {
            downloadFromSearch(item.dataset.url);
        });
    });
}

// 展开/收起分集列表
async function toggleParts(btn) {
    const item = btn.closest('.search-item');
    const partsDiv = item.querySelector('.search-parts');
    const bvid = item.dataset.bvid;

    if (!bvid) {
        alert('无法获取视频信息');
        return;
    }

    // 已展开则收起
    if (partsDiv.style.display !== 'none') {
        partsDiv.style.display = 'none';
        btn.textContent = '▶';
        return;
    }

    // 加载中
    btn.textContent = '⏳';
    partsDiv.style.display = 'block';
    partsDiv.innerHTML = '<div class="search-parts-loading">加载分集中...</div>';

    try {
        const resp = await fetch(api(`/video/pages/${bvid}`));
        const data = await resp.json();

        if (!data.pages || data.pages.length <= 1) {
            // 非分集视频：显示下载按钮
            const baseUrl = item.dataset.url.split('?')[0];
            partsDiv.innerHTML = `
                <div class="search-part-item">
                    <button class="search-part-dl" data-url="${escapeAttr(baseUrl)}">下载</button>
                    <span class="search-part-name">非分集视频</span>
                </div>
            `;
            const dlBtn = partsDiv.querySelector('.search-part-dl');
            dlBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                downloadFromSearch(dlBtn.dataset.url);
            });
            btn.textContent = '▼';
            return;
        }

        // 渲染分集列表（用 data-url 属性存储，避免 onclick 内联编码问题）
        partsDiv.innerHTML = data.pages.map(p => {
            const mins = Math.floor(p.duration / 60);
            const secs = p.duration % 60;
            const dur = p.duration > 0 ? `${mins}:${String(secs).padStart(2, '0')}` : '';
            const baseUrl = item.dataset.url.split('?')[0];
            const partUrl = `${baseUrl}?p=${p.page}`;
            return `
                <div class="search-part-item">
                    <button class="search-part-dl" data-url="${escapeAttr(partUrl)}">下载</button>
                    <span class="search-part-num">P${p.page}</span>
                    <span class="search-part-name" title="${escapeAttr(p.part)}">${escapeHtml(p.part)}</span>
                    <span class="search-part-dur">${dur}</span>
                </div>
            `;
        }).join('');

        // 绑定分集行：点击整行（按钮、标题、时长）都能下载
        partsDiv.querySelectorAll('.search-part-item:not([data-bound])').forEach(row => {
            row.setAttribute('data-bound', '1');
            const dlBtn = row.querySelector('.search-part-dl');
            row.addEventListener('click', (e) => {
                e.stopPropagation();
                if (dlBtn && dlBtn.dataset.url) {
                    downloadFromSearch(dlBtn.dataset.url);
                }
            });
        });

        btn.textContent = '▼';
    } catch (e) {
        console.error('获取分集失败:', e);
        partsDiv.innerHTML = '<div class="search-parts-empty">获取分集失败</div>';
        btn.textContent = '▶';
    }
}

// 从搜索结果下载
async function downloadFromSearch(url) {
    // URL 直接使用（data-url 属性已是原始 URL，无需再解码）
    urlInput.value = url;

    // 触发下载表单提交
    downloadForm.dispatchEvent(new Event('submit'));
}