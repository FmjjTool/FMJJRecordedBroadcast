(function () {
  'use strict';

  // Page state survives navigation; only immutable, opaque server handles are kept.
  var saved = {
    mount: 0, epoch: 0, read: 0, batchRead: 0, batchSubmit: 0,
    draft: { platform: 'netease', kind: 'playlist', target: '' },
    entity: null, selected: Object.create(null), query: '',
    order: { order: '', asc: true }, cursors: [''], pageIndex: 0,
    page: null, needsPage: false, loading: false, batchLoading: false, batchSubmitting: false,
    batch: null, batchPage: null, batchOffset: 0, batchUncertain: false,
    notice: '', batchNotice: '', pendingAction: '',
    exportState: null, exportRead: 0, exportLoading: false, exportNotice: ''
  };
  var names = { qq: 'QQ 音乐', netease: '网易云音乐', kugou: '酷狗音乐', kuwo: '酷我音乐', '5sing': '5sing 音乐' };
  var kinds = { playlist: '歌单', album: '专辑', artist: '歌手' };
  var pageSize = 50;

  window.createMusicEntityControl = function (ctx) {
    var h = ctx.h;
    var mount = ++saved.mount;
    // A previous mount cannot commit a late cached-page response into this one.
    saved.read += 1; saved.batchRead += 1;
    saved.loading = false; saved.batchLoading = saved.batchSubmitting;
    var host = h('section', { class: 'mc-panel mc-entity', 'aria-label': '在线音乐列表分页' });
    var controls = h('div', { class: 'mc-entity-controls' });
    var statusHost = h('div', { class: 'mc-status', role: 'status', 'aria-live': 'polite' });
    var rowsHost = h('div', { class: 'mc-entity-results' });
    var batchHost = h('div', { class: 'mc-entity-batch' });
    var platform = h('select', { class: 'select', 'aria-label': '在线列表平台' });
    Object.keys(names).forEach(function (key) { platform.appendChild(h('option', { value: key }, names[key])); });
    var kind = h('select', { class: 'select', 'aria-label': '在线列表类型' });
    Object.keys(kinds).forEach(function (key) { kind.appendChild(h('option', { value: key }, kinds[key])); });
    var target = h('input', { class: 'input', type: 'text', 'aria-label': '在线列表链接或 ID', placeholder: '官方链接或 ID' });
    var start = button('读取列表', startFromContext, true);
    var more = button('继续读取', continueEntity);
    var refresh = button('读取当前页', function () { readPage(currentCursor(), saved.pageIndex); });
    var query = h('input', { class: 'input', type: 'search', 'aria-label': '筛选已读取歌曲', placeholder: '歌名、歌手或专辑' });
    var filter = button('筛选', function () {
      if (locked() || !entityId()) return;
      saved.query = query.value.trim(); resetPage(); readPage('', 0);
    });
    var jobs, exportJobs;
    var downloadReview = null;
    var exportHost = h('div', { class: 'mc-entity-export', 'aria-label': '批次基础信息导出' });
    var widths = [0.5, 0.6, 5, 1.1], batchWidths = [0.6, 5, 1.1];

    function current() {
      return saved.mount === mount && host.isConnected && !host.hidden && (!ctx.isCurrent || ctx.isCurrent());
    }
    function jobBusy() { return !!jobs && (jobs.busy() || jobs.unknown()); }
    function exportBusy() { return !!exportJobs && (exportJobs.busy() || exportJobs.unknown()); }
    function locked() { return jobBusy() || exportBusy() || saved.loading || saved.batchLoading || saved.exportLoading || !!(ctx.isBusy && ctx.isBusy()); }
    function entityId() { return saved.entity && saved.entity.entity_id || ''; }
    function pickedCount() { return Object.keys(saved.selected).length; }
    function text(value) { return value == null || value === '' ? '—' : String(value); }
    function duration(value) {
      var seconds = Number(value);
      if (!Number.isFinite(seconds) || seconds <= 0) return text(value || '—');
      seconds = Math.floor(seconds);
      var s = String(seconds % 60).padStart(2, '0'), m = Math.floor(seconds / 60);
      return m >= 60 ? Math.floor(m / 60) + ':' + String(m % 60).padStart(2, '0') + ':' + s : m + ':' + s;
    }
    function count(value) { return typeof value === 'number' && Number.isFinite(value) ? String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ' ') : '未提供'; }
    function button(label, action, primary) {
      return h('button', { class: 'btn' + (primary ? ' primary' : ''), type: 'button', onclick: action }, label);
    }
    function field(label, input) { return h('label', { class: 'mc-field' }, h('span', null, label), input); }
    function rememberDraft() {
      saved.draft = { platform: platform.value, kind: kind.value, target: target.value.trim() };
    }
    function resetPage() { saved.cursors = ['']; saved.pageIndex = 0; }
    function currentCursor() { return saved.cursors[saved.pageIndex] || ''; }
    function querySpec(cursor) {
      return { entity_id: entityId(), query: saved.query,
        sort: saved.order.order || 'row_no', direction: saved.order.order ? (saved.order.asc ? 'asc' : 'desc') : 'none',
        page_size: pageSize, cursor: cursor || '' };
    }
    function summaryLine() {
      var e = saved.entity;
      if (!e) return '尚未读取在线列表。输入官方链接或 ID，点「读取列表」开始。';
      var status = e.status === 'unsupported' ? '暂不支持' : e.status === 'cancelled' ? '已取消' : e.complete ? '已完成' : '未完整';
      var pieces = [status, text(e.name || (names[e.platform] || '') + ' ' + (kinds[e.kind] || '在线列表')),
        '已读取 ' + count(e.available_total) + ' 首', '来源总数 ' + count(e.expected_total) + ' 首'];
      if (e.message) pieces.push(String(e.message));
      if (e.snapshot_kind === 'page_totals_only') pieces.push('按分页总数校验，不代表同一时刻的完整快照');
      return pieces.join(' · ');
    }
    function drawStatus() {
      if (!current()) return;
      statusHost.replaceChildren(h('div', { class: 'mc-summary' }, summaryLine()));
      if (saved.notice) statusHost.appendChild(h('div', { class: 'mc-notice', role: 'alert' }, saved.notice));
      if (saved.loading) statusHost.appendChild(h('div', { class: 'muted small' }, '读取已保存的分页结果中…'));
    }
    function sync() {
      if (!current()) return;
      var block = locked();
      [platform, kind, target, query].forEach(function (node) { node.disabled = block; });
      start.disabled = block || !target.value.trim();
      more.disabled = block || !entityId() || !saved.entity.can_continue;
      more.title = saved.entity && saved.entity.can_continue ? '手动继续下一批读取' : '当前结果不可继续读取';
      refresh.disabled = block || !entityId(); filter.disabled = block || !entityId();
      rowsHost.querySelectorAll('button,input').forEach(function (node) {
        node.disabled = block || node.getAttribute('data-mc-disabled') === 'true';
      });
      batchHost.querySelectorAll('button').forEach(function (node) {
        node.disabled = block || node.getAttribute('data-mc-disabled') === 'true';
      });
      exportHost.querySelectorAll('button').forEach(function (node) {
        var read = node.getAttribute('data-export-status') === 'true';
        node.disabled = (read ? saved.exportLoading : block) || node.getAttribute('data-mc-disabled') === 'true';
      });
    }
    function conditionalButton(label, action, disabled, title) {
      var node = button(label, action);
      node.setAttribute('data-mc-disabled', disabled ? 'true' : 'false');
      node.disabled = locked() || disabled;
      if (title) node.title = title;
      return node;
    }
    function viewSong(row) {
      if (locked() || !current() || !row || !row.song_id || !names[row.platform]) return;
      ctx.onSelectSong({ platform: String(row.platform), song_id: String(row.song_id) });
    }
    function playSong(row) {
      if (locked() || !current() || !ctx.onPlaySong || !row || !row.song_id || !names[row.platform]) return;
      ctx.onPlaySong(row);
    }
    function songActions(row) {
      var unavailable = !row.song_id || !names[row.platform];
      return h('div', { class: 'toolbar' },
        conditionalButton('播放', function () { playSong(row); }, unavailable || !ctx.onPlaySong),
        conditionalButton('查看单曲', function () { viewSong(row); }, unavailable));
    }
    function details(row) {
      var values = [ ['歌名', row.title], ['歌手', row.singer], ['专辑', row.album],
        ['时长', duration(row.duration)], ['平台', names[row.platform] || row.platform], ['歌曲 ID', row.song_id],
        ['类型', row.mode], ['来源链接', row.url] ];
      var list = h('dl', { class: 'mc-metadata' });
      values.forEach(function (pair) {
        list.appendChild(h('dt', null, pair[0])); list.appendChild(h('dd', null, text(pair[1])));
      });
      return list;
    }
    function sortBar() {
      var bar = h('div', { class: 'mc-sort toolbar', 'aria-label': '对全部已读取结果排序' });
      [ ['row_no', '序号'], ['title', '歌名'], ['singer', '歌手'], ['album', '专辑'], ['duration', '时长'] ].forEach(function (pair) {
        var active = saved.order.order === pair[0];
        var b = button(pair[1] + (active ? saved.order.asc ? ' ↑' : ' ↓' : ''), function () {
          if (locked() || !entityId()) return;
          ctx.cycleSort(saved.order, pair[0]); resetPage(); readPage('', 0);
        });
        b.className = 'btn ghost mini'; b.setAttribute('data-sort', pair[0]);
        b.setAttribute('aria-pressed', active ? 'true' : 'false'); bar.appendChild(b);
      });
      return bar;
    }
    function drawRows() {
      if (!current()) return;
      var page = saved.page;
      if (!page || !Array.isArray(page.items) || !page.items.length) {
        rowsHost.replaceChildren(h('div', { class: 'mc-empty muted small' },
          !entityId() ? '列表尚未读取；读取后可分页选择歌曲。' : saved.query ? '当前筛选无结果，可清空筛选后点「筛选」。' : '当前没有可展示的歌曲；可重读当前页或查看读取状态。'));
        sync(); return;
      }
      var selection = h('div', { class: 'toolbar mc-actions' },
        conditionalButton('本页全选', function () {
          if (locked()) return; page.items.forEach(function (row) { saved.selected[row.id] = true; }); drawRows();
        }, false),
        conditionalButton('清空选择', function () { if (!locked()) { saved.selected = Object.create(null); drawRows(); } }, !pickedCount()),
        h('span', { class: 'muted small' }, '跨页已选 ' + count(pickedCount()) + ' 首'),
        conditionalButton('生成所选批次', function () { createBatch(false); }, !pickedCount() || saved.batchUncertain),
        conditionalButton('生成整份批次', function () { createBatch(true); }, !saved.entity.complete || saved.batchUncertain,
          saved.entity.complete ? '仅为已核定完整来源生成只读批次' : '来源尚未完整，不能生成整份批次'));
      var body = h('tbody');
      page.items.forEach(function (row) {
        var box = h('input', { type: 'checkbox', 'aria-label': '选择 ' + text(row.title) });
        box.checked = !!saved.selected[row.id];
        box.addEventListener('change', function () {
          if (locked()) { box.checked = !!saved.selected[row.id]; return; }
          if (box.checked) saved.selected[row.id] = true; else delete saved.selected[row.id]; drawRows();
        });
        var tr = h('tr', null, h('td', null, box), h('td', { class: 'num' }, text(row.row_no)), h('td', null, details(row)),
          h('td', null, songActions(row)));
        body.appendChild(tr);
      });
      var table = h('table', { class: 'db-table mc-table mc-selectable mc-entity-table' },
        h('thead', null, h('tr', null, h('th', { scope: 'col' }, '选择'), h('th', { scope: 'col' }, '序号'),
          h('th', { scope: 'col' }, '歌曲信息'), h('th', { scope: 'col' }, '操作'))), body);
      var footer = h('div', { class: 'toolbar mc-table-footer' });
      var prev = saved.pageIndex > 0;
      footer.appendChild(conditionalButton('首页', function () { readPage('', 0); }, !prev));
      footer.appendChild(conditionalButton('上一页', function () { readPage(saved.cursors[saved.pageIndex - 1], saved.pageIndex - 1); }, !prev));
      footer.appendChild(h('span', { class: 'muted small' }, '第 ' + (saved.pageIndex + 1) + ' / ' + Math.max(1, Math.ceil((page.total || 0) / pageSize)) + ' 页 · 共 ' + count(page.total) + ' 首'));
      footer.appendChild(conditionalButton('下一页', function () { readPage(page.next_cursor, saved.pageIndex + 1); }, !page.has_more || !page.next_cursor));
      var wrap = h('div', { class: 'table-wrap mc-table-wrap' }, table);
      rowsHost.replaceChildren(sortBar(), selection, wrap, footer);
      ctx.columnTools(table, footer, [{ key: 'select', label: '选择' }, { key: 'row_no', label: '序号' },
        { key: 'details', label: '歌曲信息' }, { key: 'action', label: '操作' }],
      page.items.map(function (row) { return { row_no: row.row_no, details: [row.title, row.singer, row.album].map(text).join(' ') }; }), widths, { menuHost: wrap });
      sync();
    }
    function downloadPageItems(page) {
      if (!page || !Array.isArray(page.items) || !page.items.length || page.items.length > 100) return [];
      if (!page.items.every(function (row) {
        return row && (row.platform === 'qq' || row.platform === 'netease')
          && typeof row.song_id === 'string' && row.song_id
          && row.platform === page.items[0].platform;
      })) return [];
      return page.items.map(function (row) {
        return { platform: row.platform, song_id: row.song_id, name: row.title,
          singer: row.singer, album: row.album, duration: row.duration };
      });
    }
    function reviewDownloadPage() {
      if (locked() || !current() || !ctx.onDownloadPage) return;
      var items = downloadPageItems(saved.batchPage);
      if (!items.length) return;
      downloadReview = { page: saved.batchPage, items: items };
      drawBatch();
    }
    function confirmDownloadPage() {
      if (locked() || !current() || !ctx.onDownloadPage || !downloadReview
          || downloadReview.page !== saved.batchPage) return;
      var items = downloadReview.items;
      downloadReview = null;
      ctx.onDownloadPage(items);
      drawBatch();
    }
    function drawBatch() {
      if (!current()) return;
      var nodes = [];
      if (saved.batchNotice) nodes.push(h('div', { class: 'mc-notice', role: 'alert' }, saved.batchNotice));
      var b = saved.batch;
      var downloadItems = downloadPageItems(saved.batchPage);
      if (ctx.onDownloadPlatform) ctx.onDownloadPlatform(downloadItems.length ? downloadItems[0].platform : '');
      if (downloadReview && downloadReview.page !== saved.batchPage) downloadReview = null;
      if (!b) { batchHost.replaceChildren.apply(batchHost, nodes); return; }
      nodes.push(h('div', { class: 'mc-summary' }, '只读批次 · 共 ' + count(b.total) + ' 首 · ' +
        (b.scope === 'entity' ? '整份来源' : '人工选择') + ' · 创建时来源' + (b.source_complete ? '已完整' : '未完整')));
      if (saved.batchLoading) nodes.push(h('div', { class: 'muted small' }, '读取批次分页中…'));
      var p = saved.batchPage;
      if (!p) {
        nodes.push(conditionalButton('读取批次首页', function () { readBatch(0); }, false));
        batchHost.replaceChildren.apply(batchHost, nodes); sync(); return;
      }
      var body = h('tbody');
      (p.items || []).forEach(function (row) {
        body.appendChild(h('tr', null, h('td', { class: 'num' }, text(row.row_no)), h('td', null, details(row)),
          h('td', null, songActions(row))));
      });
      var table = h('table', { class: 'db-table mc-table' }, h('thead', null,
        h('tr', null, h('th', { scope: 'col' }, '序号'), h('th', { scope: 'col' }, '歌曲信息'), h('th', { scope: 'col' }, '操作'))), body);
      var footer = h('div', { class: 'toolbar mc-table-footer' });
      footer.appendChild(conditionalButton('批次首页', function () { readBatch(0); }, saved.batchOffset === 0));
      footer.appendChild(conditionalButton('批次上一页', function () { readBatch(Math.max(0, saved.batchOffset - pageSize)); }, saved.batchOffset === 0));
      footer.appendChild(h('span', { class: 'muted small' }, '第 ' + (Math.floor(saved.batchOffset / pageSize) + 1) + ' / ' + Math.max(1, Math.ceil(b.total / pageSize)) + ' 页 · 共 ' + count(b.total) + ' 首'));
      footer.appendChild(conditionalButton('批次下一页', function () { readBatch(p.next_offset); }, !p.has_more || typeof p.next_offset !== 'number'));
      footer.appendChild(conditionalButton('批次末页', function () { readBatch(Math.max(0, Math.floor((b.total - 1) / pageSize) * pageSize)); }, !p.has_more));
      var wrap = h('div', { class: 'table-wrap mc-table-wrap' }, table);
      nodes.push(wrap, footer);
      nodes.push(h('div', { class: 'toolbar mc-actions' }, conditionalButton('下载本页歌曲'
        + (downloadItems.length ? '（' + downloadItems.length + '）' : ''), reviewDownloadPage,
        !downloadItems.length || !ctx.onDownloadPage, '仅下载当前批次页的 QQ / 网易云歌曲')));
      if (downloadReview) {
        var songList = h('ol', { class: 'small mc-wrap' });
        downloadReview.items.forEach(function (row) {
          songList.appendChild(h('li', null, text(row.name) + ' · ' + text(row.singer)));
        });
        nodes.push(h('section', { 'aria-label': '本页下载确认' },
          h('div', { class: 'mc-summary' }, '下载第 ' + (Math.floor(saved.batchOffset / pageSize) + 1)
            + ' 页这 ' + downloadReview.items.length + ' 首歌曲？使用上方音质、换源及封面选项。'),
          songList, h('div', { class: 'small mc-wrap' }, '只执行本页，不自动翻页。基础列表可能不含封面或完整歌词信息。'),
          h('div', { class: 'toolbar mc-actions' },
            conditionalButton('返回批次', function () { downloadReview = null; drawBatch(); }, false),
            conditionalButton('确认下载本页', confirmDownloadPage, false))));
      }
      batchHost.replaceChildren.apply(batchHost, nodes);
      ctx.columnTools(table, footer, [{ key: 'row_no', label: '序号' }, { key: 'details', label: '歌曲信息' }, { key: 'action', label: '操作' }],
        (p.items || []).map(function (row) { return { row_no: row.row_no, details: [row.title, row.singer, row.album].map(text).join(' ') }; }), batchWidths, { menuHost: wrap });
      sync();
    }
    function exportValid(result, id) {
      if (!result || result.batch_id !== id || !saved.batch || result.revision !== saved.batch.revision
          || result.total !== saved.batch.total || !Number.isSafeInteger(result.total) || result.total < 1 || result.total > 10000
          || !Number.isSafeInteger(result.completed_count) || !Number.isSafeInteger(result.remaining_count)
          || result.completed_count < 0 || result.remaining_count < 0
          || result.completed_count + result.remaining_count !== result.total || !Array.isArray(result.completed_ranges)
          || result.completed_ranges.length > 34 || result.round_limit !== 300 || result.format !== 'basic_all'
          || result.basic_fields_only !== true) return false;
      var end = 0;
      if (!result.completed_ranges.every(function (range) {
        if (!range || range.start !== end + 1 || !Number.isSafeInteger(range.end)
            || range.end < range.start || range.end - range.start >= 300) return false;
        end = range.end; return true;
      }) || end !== result.completed_count) return false;
      if (result.remaining_count ? (!result.remaining_range || result.remaining_range.start !== end + 1
          || result.remaining_range.end !== result.total) : result.remaining_range !== null) return false;
      var p = result.plan;
      if (!p) return result.status === 'ready' && end === 0;
      if (!/^p_[A-Za-z0-9_-]{32}$/.test(p.plan_id) || p.batch_id !== id || p.revision !== result.revision
          || p.format !== 'basic_all' || p.status !== result.status
          || ['prepared','queued','running','awaiting_job','completed','failed','cancelled','closed'].indexOf(p.status) < 0
          || !Number.isSafeInteger(p.offset) || p.offset < 0 || !Number.isSafeInteger(p.count)
          || p.count < 1 || p.count > 300 || p.offset + p.count > result.total
          || !p.range || p.range.start !== p.offset + 1 || p.range.end !== p.offset + p.count) return false;
      return p.status === 'completed' ? p.offset + p.count === end : p.offset === end;
    }
    function drawExport() {
      if (!current()) return;
      var nodes = [], b = saved.batch, e = saved.exportState;
      if (!b) { exportHost.replaceChildren(); return; }
      if (saved.exportNotice) nodes.push(h('div', { class: 'mc-notice', role: 'alert' }, saved.exportNotice));
      nodes.push(h('div', { class: 'small mc-wrap' }, '基础信息导出 · JSON、Excel、Markdown · 每轮最多 300 首；不补充歌词、封面或音频。'));
      if (e) {
        nodes.push(h('div', { class: 'mc-summary', role: 'status' }, '共 ' + count(e.total) + ' 首 · 已导出 ' + count(e.completed_count)
          + ' 首 · 剩余 ' + count(e.remaining_count) + ' 首' + (e.remaining_range ? '（第 ' + count(e.remaining_range.start) + '–' + count(e.remaining_range.end) + ' 首）' : '')));
        if (e.completed_ranges.length) nodes.push(h('div', { class: 'small mc-wrap' }, '已完成范围：' + e.completed_ranges.map(function (r) { return r.start + '–' + r.end; }).join('、')));
        var p = e.plan;
        if (p && p.status === 'prepared') nodes.push(h('div', { class: 'mc-summary' }, '本轮待确认：第 ' + p.range.start + '–' + p.range.end + ' 首，共 ' + p.count + ' 首。'));
        if (e.status === 'cancelled' || e.status === 'failed') nodes.push(h('div', { class: 'small mc-wrap' }, '本轮未计入已完成范围；可重新准备本轮并确认。'));
      }
      var actions = h('div', { class: 'toolbar mc-actions' });
      var read = button('重读导出状态', readExportStatus); read.setAttribute('data-export-status', 'true'); actions.appendChild(read);
      var done = e && e.remaining_count === 0;
      actions.appendChild(conditionalButton(e && e.completed_count ? '准备下一轮导出' : '准备基础信息导出', prepareExport, !!done || exportBusy()));
      if (e && e.plan && e.plan.status === 'prepared') actions.appendChild(conditionalButton('确认导出第 ' + e.plan.range.start + '–' + e.plan.range.end + ' 首', confirmExport, false));
      nodes.push(actions); exportHost.replaceChildren.apply(exportHost, nodes);
    }
    function readExportStatus() {
      if (!saved.batch || saved.exportLoading) return;
      var request = ++saved.exportRead, id = saved.batch.batch_id;
      saved.exportLoading = true; saved.exportNotice = ''; drawExport(); sync();
      ctx.post('/api/music-complete/entity/export/status', { batch_id: id }).then(function (result) {
        if (request !== saved.exportRead || !saved.batch || saved.batch.batch_id !== id) return;
        if (!exportValid(result, id)) throw new Error('导出状态未匹配');
        saved.exportState = result;
        if (exportJobs.settleExportStatus(result)) saved.exportNotice = '已核定本轮未计入完成范围；可重新准备并再次确认。';
      }).catch(function () {
        if (request === saved.exportRead && saved.batch && saved.batch.batch_id === id) saved.exportNotice = '读取导出状态失败，原批次已保留。请重读状态后继续。';
      }).finally(function () {
        if (request === saved.exportRead) { saved.exportLoading = false; if (saved.paint) saved.paint(); }
      });
    }
    function prepareExport() {
      if (locked() || !saved.batch || !current()) return;
      var request = ++saved.exportRead, id = saved.batch.batch_id;
      saved.exportLoading = true; saved.exportNotice = ''; drawExport(); sync();
      ctx.post('/api/music-complete/entity/export/prepare', { batch_id: id, format: 'basic_all' }).then(function (result) {
        if (request !== saved.exportRead || !saved.batch || saved.batch.batch_id !== id) return;
        if (!exportValid(result, id) || !result.plan || result.plan.status !== 'prepared'
            || result.plan.batch_id !== id || result.plan.revision !== result.revision
            || result.plan.offset !== result.completed_count || !Number.isSafeInteger(result.plan.count)
            || result.plan.count < 1 || result.plan.count > 300 || result.plan.offset + result.plan.count > result.total
            || !result.plan.range || result.plan.range.start !== result.plan.offset + 1
            || result.plan.range.end !== result.plan.offset + result.plan.count) throw new Error('导出范围未匹配');
        saved.exportState = result;
      }).catch(function () {
        if (request === saved.exportRead && saved.batch && saved.batch.batch_id === id) saved.exportNotice = '准备导出未确认。请点「重读导出状态」核对，尚未执行导出。';
      }).finally(function () {
        if (request === saved.exportRead) { saved.exportLoading = false; if (saved.paint) saved.paint(); }
      });
    }
    function confirmExport() {
      if (locked() || !saved.batch || !saved.exportState || !current()) return;
      var e = saved.exportState, p = e.plan;
      if (!p || p.status !== 'prepared' || p.batch_id !== saved.batch.batch_id) return;
      if (!window.confirm('导出第 ' + p.range.start + '–' + p.range.end + ' 首基础信息（本轮 ' + p.count + ' 首）？\n\n'
          + '批次共 ' + e.total + ' 首，已完成 ' + e.completed_count + ' 首。本轮后剩余 ' + (e.remaining_count - p.count)
          + ' 首，下一轮需要再次确认。只导出已读取的基础字段。')) return;
      saved.exportNotice = '';
      exportJobs.start('/api/music-complete/entity/export/start', { plan_id: p.plan_id, batch_id: p.batch_id,
        revision: p.revision, offset: p.offset, count: p.count, format: p.format, confirmed: true }); sync();
    }
    function redraw() { drawStatus(); drawRows(); drawBatch(); drawExport(); sync(); }
    function readPage(cursor, index) {
      if (locked() || !entityId()) return;
      var request = ++saved.read, epoch = saved.epoch, id = entityId();
      saved.loading = true; saved.notice = ''; drawStatus(); sync();
      ctx.post('/api/music-complete/entity/query', querySpec(cursor)).then(function (result) {
        if (saved.mount !== mount || request !== saved.read || epoch !== saved.epoch || id !== entityId()) return;
        if (!result || result.entity_id !== id || !Array.isArray(result.items) || !Number.isSafeInteger(result.total) || result.total < 0) throw new Error('invalid cached page');
        saved.loading = false; saved.page = result; saved.needsPage = false;
        saved.pageIndex = index; saved.cursors[index] = cursor || ''; saved.cursors.length = index + 1;
        redraw();
      }).catch(function () {
        if (saved.mount !== mount || request !== saved.read || epoch !== saved.epoch || id !== entityId()) return;
        saved.loading = false; saved.notice = '读取当前页失败，已有结果已保留。点「读取当前页」重试。'; redraw();
      });
    }
    function readBatch(offset) {
      if (locked() || !saved.batch || typeof offset !== 'number') return;
      var request = ++saved.batchRead, id = saved.batch.batch_id;
      saved.batchLoading = true; saved.batchNotice = ''; drawBatch(); sync();
      ctx.post('/api/music-complete/entity/batch/page', { batch_id: id, offset: offset, page_size: pageSize }).then(function (result) {
        if (saved.mount !== mount || request !== saved.batchRead || !saved.batch || id !== saved.batch.batch_id) return;
        if (!result || result.batch_id !== id || !Array.isArray(result.items)) throw new Error('invalid batch page');
        saved.batchLoading = false; saved.batchPage = result; saved.batchOffset = offset; drawBatch(); sync();
      }).catch(function () {
        if (saved.mount !== mount || request !== saved.batchRead || !saved.batch || id !== saved.batch.batch_id) return;
        saved.batchLoading = false; saved.batchNotice = '读取批次分页失败，批次已保留。点「读取批次首页」重试。';
        if (current()) {
          drawBatch(); batchHost.appendChild(conditionalButton('读取批次首页', function () { readBatch(0); }, false)); sync();
        }
      });
    }
    function createBatch(all) {
      if (locked() || !entityId() || saved.batchUncertain || (all && !saved.entity.complete)) return;
      var ids = Object.keys(saved.selected);
      if (!all && !ids.length) return;
      var payload = { entity_id: entityId() };
      if (all) payload.all = true; else payload.ids = ids;
      var request = ++saved.batchSubmit, epoch = saved.epoch;
      saved.batchLoading = true; saved.batchSubmitting = true; saved.batchNotice = ''; drawBatch(); sync();
      ctx.post('/api/music-complete/entity/batch', payload).then(function (result) {
        // Save an accepted handle even after navigation; never repeat a creation.
        if (request !== saved.batchSubmit || epoch !== saved.epoch) return;
        if (!result || typeof result.batch_id !== 'string' || !result.batch_id || !Number.isSafeInteger(result.total) || result.total < 1) throw new Error('invalid batch receipt');
        saved.batchLoading = false; saved.batchSubmitting = false;
        saved.batch = result; saved.batchPage = null; saved.batchOffset = 0;
        saved.exportState = null; saved.exportNotice = ''; saved.exportRead += 1; saved.exportLoading = false;
        if (saved.paint) saved.paint();
      }).catch(function () {
        if (request !== saved.batchSubmit || epoch !== saved.epoch) return;
        saved.batchLoading = false; saved.batchSubmitting = false; saved.batchUncertain = true;
        saved.batchNotice = '批次提交结果未确认，已保留现有句柄。为避免重复生成，本次不自动重发。';
        if (saved.paint) saved.paint();
      });
    }
    function acceptSummary(result) {
      if (!result || typeof result !== 'object') return;
      if (!result.entity_id && result.status !== 'unsupported') return;
      var old = saved.entity;
      var changed = !old || old.entity_id !== result.entity_id || old.revision !== result.revision;
      saved.entity = result; saved.notice = ''; saved.pendingAction = '';
      if (changed) {
        saved.epoch += 1; saved.read += 1; saved.loading = false;
        saved.selected = Object.create(null); saved.page = null; resetPage();
        if (!old || old.entity_id !== result.entity_id) saved.batchUncertain = false;
      }
      saved.needsPage = !!result.entity_id && (changed || !saved.page);
      redraw();
      if (current() && saved.needsPage && !jobBusy()) readPage(currentCursor(), saved.pageIndex);
    }
    function startFromContext() {
      if (locked() || !current()) return;
      rememberDraft();
      if (!target.value.trim()) { saved.notice = '请输入官方链接或 ID 后再读取列表。'; target.focus(); drawStatus(); return; }
      saved.pendingAction = 'start'; saved.notice = '';
      var outcome = jobs.start('/api/music-complete/entity/start', {
        platform: saved.draft.platform, kind: saved.draft.kind, target: saved.draft.target
      });
      Promise.resolve(outcome).catch(function () { redraw(); }); sync();
    }
    function continueEntity() {
      if (locked() || !entityId() || !saved.entity.can_continue || !current()) return;
      saved.pendingAction = 'continue'; saved.notice = '';
      var outcome = jobs.start('/api/music-complete/entity/continue', { entity_id: entityId() });
      Promise.resolve(outcome).catch(function () { redraw(); }); sync();
    }
    function setContext(value) {
      value = value || {};
      if (Object.prototype.hasOwnProperty.call(value, 'visible')) host.hidden = !value.visible;
      if (names[value.platform]) saved.draft.platform = value.platform;
      if (kinds[value.kind]) saved.draft.kind = value.kind;
      if (typeof value.target === 'string') saved.draft.target = value.target;
      platform.value = saved.draft.platform; kind.value = saved.draft.kind; target.value = saved.draft.target;
      refreshContext();
    }
    function refreshContext() {
      if (!current()) return;
      query.value = saved.query;
      redraw();
      if (saved.needsPage && !locked() && entityId()) readPage(currentCursor(), saved.pageIndex);
    }
    [platform, kind].forEach(function (node) {
      node.addEventListener('change', function () { rememberDraft(); sync(); });
      node.addEventListener('wheel', function (event) { event.preventDefault(); }, { passive: false });
    });
    target.addEventListener('input', function () { rememberDraft(); sync(); });
    target.addEventListener('keydown', function (event) { if (event.key === 'Enter') startFromContext(); });
    query.addEventListener('keydown', function (event) { if (event.key === 'Enter') filter.click(); });
    controls.appendChild(h('div', { class: 'mc-form-grid' }, field('平台', platform), field('类型', kind), field('链接或 ID', target)));
    controls.appendChild(h('div', { class: 'toolbar mc-actions' }, more, refresh, start));
    controls.appendChild(h('div', { class: 'toolbar mc-filter' }, field('筛选歌曲', query), filter));
    jobs = ctx.jobPanel('music-complete-entity', acceptSummary, function () {
      redraw();
      if (current() && saved.needsPage && !locked() && entityId()) readPage('', 0);
    });
    exportJobs = ctx.jobPanel('music-entity-export', function (result) {
      if (saved.batch && exportValid(result, saved.batch.batch_id)) { saved.exportState = result; saved.exportNotice = ''; }
      if (saved.paint) saved.paint();
      if (saved.batch && result && result.batch_id === saved.batch.batch_id) readExportStatus();
    }, function () { redraw(); });
    host.appendChild(controls); host.appendChild(jobs.node); host.appendChild(statusHost); host.appendChild(rowsHost); host.appendChild(batchHost);
    host.appendChild(exportHost); host.appendChild(exportJobs.node);
    platform.value = saved.draft.platform; kind.value = saved.draft.kind; target.value = saved.draft.target; query.value = saved.query;
    saved.paint = function () {
      if (!current()) return;
      redraw();
      if (saved.batch && !saved.batchPage && !locked()) readBatch(0);
    };
    // Mounting does not start a platform request; callers invoke refresh after attachment.
    return { host: host, setContext: setContext, refreshContext: refreshContext, startFromContext: startFromContext };
  };
}());
