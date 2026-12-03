(function () {
  'use strict';
  // Opaque handles live only in this tab's memory. No storage, provider URLs or downloads.
  var jobs = Object.create(null);
  var local = {
    snapshot: '', result: null, selected: new Set(), filters: {}, order: { order: '', asc: true },
    cursors: [''], page: 0, batch: null, batchResult: null, batchCursors: [''], batchPage: 0,
    match: null, matchResult: null, matchOffset: 0, pending: false, error: '', opened: false, batchUnknown: false,
    platforms: ['qq', 'netease', 'kugou', 'kuwo', '5sing'], generation: 0
  };
  var platformNames = { qq: 'QQ 音乐', netease: '网易云音乐', kugou: '酷狗音乐', kuwo: '酷我音乐', '5sing': '5sing 音乐' };
  function value(v) { return v == null || v === '' ? '—' : String(v); }
  function safeError(error) { return error && error.message ? String(error.message) : '连接未完成，请保留当前任务并重读状态'; }

  function makeJobPanel(ctx, namespace, onSummary, onChanged) {
    var h = ctx.h;
    var state = jobs[namespace] || (jobs[namespace] = { id: '', pending: false, active: false, unknown: false,
      job: null, summary: null, error: '', epoch: 0, summaryVersion: 0, timer: null, polling: false, listener: null });
    var node = h('div', { class: 'mc-job', 'aria-label': '任务状态' });
    var seenSummary = -1;
    function current() { return node.isConnected && (!ctx.isCurrent || ctx.isCurrent()); }
    function notify() { if (state.listener) state.listener(); }
    function changed() {
      if (state.summary && seenSummary !== state.summaryVersion) {
        seenSummary = state.summaryVersion;
        onSummary(state.summary, state.job || {});
      }
      if (!current()) return;
      render();
      if (onChanged) onChanged();
    }
    state.listener = changed;
    state.scheduleCurrent = function () { if (current()) schedule(); };
    state.pollCurrent = function () { if (current() && state.active) poll(); };
    function schedule() {
      clearTimeout(state.timer);
      state.timer = setTimeout(function () {
        if (current() && state.active && !state.error) poll();
      }, 700);
    }
    function poll() {
      if (!state.id || state.pending || state.polling) return Promise.resolve();
      var epoch = state.epoch, id = state.id;
      state.polling = true;
      return ctx.api('/api/jobs/' + encodeURIComponent(id)).then(function (job) {
        if (state.epoch !== epoch || state.id !== id) return;
        if (!job || job.id !== id || ['queued','running','stopping','done','error','cancelled'].indexOf(job.status) < 0
            || namespace === 'music-entity-export' && job.kind !== 'music_entity_basic_export') throw new Error('任务编号或类型未匹配');
        state.job = job;
        state.error = '';
        state.unknown = false;
        state.active = ['done', 'error', 'cancelled'].indexOf(job.status) < 0;
        if (!state.active && job.result) { state.summary = job.result; state.summaryVersion += 1; }
        if (!state.active && job.status === 'error') state.error = job.error || '任务失败，请检查输入后重试';
      }).catch(function (error) {
        if (state.epoch === epoch && state.id === id) state.error = '任务状态读取失败：' + safeError(error) + '。可重读原任务';
      }).finally(function () {
        state.polling = false; notify();
        if (state.active && !state.error && state.scheduleCurrent) state.scheduleCurrent();
      });
    }
    function start(path, payload) {
      if (state.pending || state.active || state.unknown || (ctx.isBusy && ctx.isBusy())) return Promise.resolve(false);
      var epoch = ++state.epoch;
      state.pending = true; state.active = false; state.id = ''; state.job = null;
      state.summary = null; state.error = ''; state.unknown = false;
      state.exportSubmission = namespace === 'music-entity-export' && path === '/api/music-complete/entity/export/start'
        ? { plan_id: payload.plan_id, batch_id: payload.batch_id, revision: payload.revision,
          offset: payload.offset, count: payload.count, format: payload.format } : null;
      notify();
      return ctx.post(path, payload).then(function (result) {
        if (epoch !== state.epoch) return false;
        var id = typeof result.job === 'string' ? result.job : result.job && result.job.id;
        if (typeof id !== 'string' || !/^[0-9a-f]{12}$/.test(id)) throw new Error('未收到有效任务编号');
        state.id = id; state.active = true; state.unknown = false;
        return true;
      }).catch(function (error) {
        if (epoch !== state.epoch) return false;
        state.unknown = true;
        state.error = '提交结果未确认：' + safeError(error) + '。为避免重复，开始操作已锁定；可填入任务页中的原任务编号重读';
        return false;
      }).finally(function () {
        state.pending = false; notify();
        // A late response is retained even after navigation; the current mount owns polling.
        if (state.active && state.pollCurrent) state.pollCurrent();
      });
    }
    function resume() { state.error = ''; notify(); return poll(); }
    function settleExportStatus(result) {
      var submitted = state.exportSubmission, p = result && result.plan;
      if (namespace !== 'music-entity-export' || !state.unknown || state.pending || state.id || !submitted || !p
          || ['failed','cancelled'].indexOf(result.status) < 0 || p.status !== result.status
          || result.batch_id !== submitted.batch_id || result.revision !== submitted.revision
          || result.completed_count !== submitted.offset
          || Object.keys(submitted).some(function (key) { return p[key] !== submitted[key]; })) return false;
      // The caller already validated this frozen batch DTO. Only an explicit
      // terminal read for the same submitted plan can unlock manual preparation.
      state.unknown = false; state.error = ''; state.exportSubmission = null;
      state.epoch += 1; notify(); return true;
    }
    function reconnectExport(id) {
      if (state.pending || state.polling || !state.unknown || state.id || !state.exportSubmission) return Promise.resolve(false);
      var epoch = ++state.epoch, submitted = state.exportSubmission;
      state.pending = true; state.error = ''; notify();
      return ctx.api('/api/jobs/' + encodeURIComponent(id)).then(function (job) {
        if (state.epoch !== epoch) return false;
        var result = job && job.result, p = result && result.plan;
        // An entered ID is only a candidate. Do not expose its cancellation or
        // attachment capability until the completed receipt proves this plan.
        if (!job || job.id !== id || job.kind !== 'music_entity_basic_export' || job.status !== 'done'
            || !result || !p || result.batch_id !== submitted.batch_id || result.revision !== submitted.revision
            || result.format !== submitted.format || result.basic_fields_only !== true
            || result.status !== 'awaiting_job' || p.status !== 'awaiting_job' || result.completed_count !== submitted.offset
            || Object.keys(submitted).some(function (key) { return p[key] !== submitted[key]; })
            || !p.range || p.range.start !== submitted.offset + 1 || p.range.end !== submitted.offset + submitted.count) {
          throw new Error('原导出任务尚未完成或任务回执未匹配');
        }
        state.id = id; state.job = job; state.active = false; state.unknown = false;
        state.summary = result; state.summaryVersion += 1; state.error = '';
        return true;
      }).catch(function () {
        if (state.epoch === epoch) state.error = '重接任务未确认。请核对原任务编号，待原任务完成后重读；导出仍保持锁定。';
        return false;
      }).finally(function () {
        if (state.epoch === epoch) { state.pending = false; notify(); }
      });
    }
    function cancel() {
      if (!state.id || !state.active || state.pending) return Promise.resolve();
      state.pending = true; notify();
      return ctx.post('/api/jobs/' + encodeURIComponent(state.id) + '/cancel', {}).then(function () {
        state.error = '';
      }).catch(function (error) { state.error = '取消请求未确认：' + safeError(error) + '。保留任务编号并重读状态'; })
        .finally(function () { state.pending = false; notify(); poll(); });
    }
    function render() {
      node.replaceChildren();
      if (!state.id && !state.pending && !state.error) return;
      var status = state.unknown ? '提交结果未确认' : state.pending ? (state.id ? '正在提交取消请求' : '正在提交任务') :
        state.active ? '进行中' : state.job && state.job.status === 'cancelled' ? '已取消' :
          state.job && state.job.status === 'error' ? '失败' : '已完成';
      var progress = h('progress', { class: 'mc-progress', max: '1', 'aria-label': status });
      if (state.job && typeof state.job.progress === 'number') progress.value = state.job.progress;
      if (!state.active && !state.pending) progress.value = state.job && state.job.status === 'done' ? 1 :
        (state.job && Number(state.job.progress)) || 0;
      var actions = h('div', { class: 'mc-actions' });
      if (state.active) actions.appendChild(h('button', { class: 'btn small', type: 'button', disabled: state.pending,
        onclick: cancel }, '取消任务'));
      if (state.id) actions.appendChild(h('button', { class: 'btn small', type: 'button', disabled: state.pending || state.polling,
        onclick: resume }, '重读任务'));
      node.appendChild(h('div', { class: 'mc-job-status', role: 'status' }, status + (state.id ? ' · 任务 ' + state.id : '')));
      node.appendChild(progress);
      if (state.job && state.job.message) node.appendChild(h('div', { class: 'small mc-wrap' }, state.job.message));
      if (state.error) node.appendChild(h('div', { class: 'mc-error', role: 'alert' }, state.error));
      if (state.unknown) {
        var handle = h('input', { class: 'input', 'aria-label': '原任务编号', placeholder: '任务页中的原任务编号', maxlength: '128' });
        actions.appendChild(handle);
        actions.appendChild(h('button', { class: 'btn small', type: 'button', disabled: state.pending || state.polling, onclick: function () {
          if (state.pending || state.polling) return;
          var id = handle.value.trim();
          if (!/^[0-9a-f]{12}$/.test(id)) { handle.focus(); return; }
          if (namespace === 'music-entity-export') { reconnectExport(id); return; }
          state.id = id; state.active = true; state.unknown = false; state.error = ''; state.epoch += 1; resume();
        } }, '重接任务'));
      }
      if (state.job && state.job.id === state.id && state.job.status === 'done'
          && /^[0-9a-f]{12}$/.test(state.id) && state.job.download === '/api/jobs/' + state.id + '/download'
          && Array.isArray(state.job.files) && state.job.files.length && typeof ctx.withToken === 'function') {
        actions.appendChild(h('a', { class: 'btn primary', href: ctx.withToken(state.job.download), download: '' }, '导出结果包'));
      }
      node.appendChild(actions);
    }
    render();
    setTimeout(function () { if (current()) { changed(); if (state.active && !state.error) poll(); } }, 0);
    return { node: node, busy: function () { return state.pending || state.active; },
      unknown: function () { return state.unknown; }, start: start, resume: resume, cancel: cancel,
      getState: function () { return state; }, settleExportStatus: settleExportStatus };
  }

  window.MusicCompleteUI = { jobPanel: makeJobPanel };
  window.createMusicCompleteControl = function (ctx) {
    var h = ctx.h;
    var button = h('button', { class: 'btn', type: 'button', 'data-mc': 'open' }, '从完整歌曲选择');
    var host = h('section', { class: 'music-complete mc-panel', 'aria-label': '完整歌曲选择', hidden: true });
    var body = h('div');
    var visible = false;
    var requestEpoch = 0;
    var capture = makeJobPanel(ctx, 'local-capture', function (result) {
      if (result.snapshot_id) {
        var different = local.snapshot !== result.snapshot_id;
        local.snapshot = result.snapshot_id;
        if (different) { local.selected.clear(); local.cursors = ['']; local.page = 0; local.result = null; }
        if (current()) queryLocal(false);
      } else if (result.message) { local.error = result.message; draw(); }
    }, sync);
    var matchJob = makeJobPanel(ctx, 'local-match', function (result) {
      local.match = result;
      if (result.match_id && current()) queryMatches(0);
      else draw();
    }, sync);
    host.appendChild(capture.node); host.appendChild(body); host.appendChild(matchJob.node);
    function current() { return host.isConnected && (!ctx.isCurrent || ctx.isCurrent()); }
    function locked() { return local.pending || capture.busy() || matchJob.busy() || (ctx.isBusy && ctx.isBusy()); }
    function sync() {
      if (!current()) return;
      var lock = locked();
      button.disabled = !!(ctx.isBusy && ctx.isBusy());
      body.querySelectorAll('input,select,button,textarea').forEach(function (control) {
        var key = control.dataset.mc;
        if (key === 'capture') control.disabled = lock || capture.unknown();
        else if (key === 'match-start') control.disabled = lock || matchJob.unknown();
        else if (key === 'match-continue') control.disabled = lock || matchJob.unknown() || !local.match || !local.match.can_continue;
        else control.disabled = lock || control.dataset.mcDisabled === 'true';
      });
    }
    function action(label, callback, disabled, key) {
      var b = h('button', { class: 'btn small', type: 'button', onclick: function () { if (!locked()) callback(); },
        disabled: !!disabled, 'data-mc-disabled': disabled ? 'true' : 'false', 'data-mc': key || '' }, label);
      return b;
    }
    function request(path, payload, accept, rejected) {
      if (local.pending) return Promise.resolve();
      local.pending = true; local.error = ''; var token = ++requestEpoch, generation = ++local.generation;
      sync();
      return ctx.post('/api/music-complete/' + path, payload).then(function (result) {
        if (generation !== local.generation) return;
        accept(result);
      }).catch(function (error) {
        if (generation === local.generation) local.error = '读取失败：' + safeError(error) + '。可保留当前选择后重试';
        if (generation === local.generation && rejected) rejected();
      }).finally(function () {
        if (generation === local.generation) local.pending = false;
        if (local.notify) local.notify();
      });
    }
    function spec() {
      return Object.assign({}, local.filters, { snapshot_id: local.snapshot, page_size: 50,
        sort: local.order.order || 'row_no', direction: local.order.order ? (local.order.asc ? 'asc' : 'desc') : 'none',
        cursor: local.cursors[local.page] || '' });
    }
    function queryLocal(reset) {
      if (!local.snapshot || local.pending) return;
      if (reset) { local.page = 0; local.cursors = ['']; }
      return request('local/query', spec(), function (result) {
        local.result = result;
        if (result.next_cursor) local.cursors[local.page + 1] = result.next_cursor;
        if (result.message && ['ready', 'empty'].indexOf(result.status) < 0) local.error = result.message;
      });
    }
    function createBatch(payload) {
      if (local.batchUnknown) return;
      return request('local/batch', payload, function (result) {
        if (!result.batch_id) { local.error = result.message || '批次未创建，请检查选择后重试'; return; }
        local.batch = result; local.batchResult = result; local.batchPage = -1; local.batchCursors = [''];
        local.match = null; local.matchResult = null;
      }, function () {
        local.batchUnknown = true;
        local.error = '批次提交结果未确认，已保留原批次；为避免重复生成，本次不重发。';
      });
    }
    function queryBatch(page) {
      if (!local.batch) return;
      return request('local/batch/page', { batch_id: local.batch.batch_id, page_size: 50,
        cursor: local.batchCursors[page] || '' }, function (result) {
        local.batchPage = page; local.batchResult = result;
        if (result.next_cursor) local.batchCursors[page + 1] = result.next_cursor;
      });
    }
    function queryMatches(offset) {
      if (!local.match || !local.match.match_id) return;
      return request('match/result', { match_id: local.match.match_id, offset: offset, page_size: 20 }, function (result) {
        local.matchResult = result; local.matchOffset = offset;
      });
    }
    function pager(container, page, total, hasMore, previous, next, extra) {
      var line = h('div', { class: 'mc-actions mc-pager' },
        action('首页', function () { previous(0); }, page <= 0),
        action('上一页', function () { previous(Math.max(0, page - 1)); }, page <= 0),
        h('span', { class: 'small', role: 'status' }, '第 ' + (page + 1) + ' 页 · 共 ' + value(total) + ' 首'),
        action('下一页', next, !hasMore));
      if (extra) line.appendChild(extra);
      container.appendChild(line);
    }
    function table(container, rows, columns, options) {
      options = options || {};
      var header = h('tr');
      columns.forEach(function (column) {
        var th = h('th', { scope: 'col' });
        if (column.sort) {
          var active = local.order.order === column.key;
          th.setAttribute('aria-sort', active ? local.order.asc ? 'ascending' : 'descending' : 'none');
          th.appendChild(action(column.label + (active ? local.order.asc ? ' ↑' : ' ↓' : ''), function () {
            ctx.cycleSort(local.order, column.key); queryLocal(true);
          }, false, 'sort-' + column.key));
        } else th.textContent = column.label;
        header.appendChild(th);
      });
      var tbody = h('tbody');
      rows.forEach(function (row) {
        var tr = h('tr', { 'data-mc-row': row.id || '' });
        columns.forEach(function (column) { tr.appendChild(h('td', { class: 'mc-wrap', 'data-label': column.label }, column.render(row))); });
        tbody.appendChild(tr);
      });
      var t = h('table', { class: 'db-table mc-table' + (columns[0].key === 'selection' ? ' mc-selectable' : '') }, h('thead', null, header), tbody);
      var wrap = h('div', { class: 'mc-table-wrap' }, t), tools = h('div', { class: 'mc-actions mc-widths' });
      container.appendChild(wrap); container.appendChild(tools);
      ctx.columnTools(t, tools, columns, rows, columns.map(function (column) {
        return column.key === 'selection' ? 0.4 : column.key === 'action' ? 1 : 2;
      }), { menuHost: wrap });
    }
    function metadata(row) {
      return h('div', null, h('div', null, value(row.title)), h('div', { class: 'small' }, value(row.singer)),
        h('div', { class: 'small' }, '序号 ' + value(row.row_no) + ' · 时长 ' + value(row.duration)));
    }
    function albumMeta(row) {
      return h('div', null, h('div', null, value(row.album)), h('div', { class: 'small' }, value(row.date)),
        h('div', { class: 'small' }, '曲序 ' + value(row.track_no)));
    }
    function drawLocal() {
      var group = h('div', { class: 'mc-fields' });
      [['query', '选中文本 / 关键词', 'text'], ['singer', '歌手', 'text'], ['album', '专辑', 'text'],
        ['date_from', '起始日期', 'date'], ['date_to', '结束日期', 'date']].forEach(function (item) {
        var input = h('input', { class: 'input', type: item[2], value: local.filters[item[0]] || '', 'data-mc-filter': item[0],
          'aria-label': item[1], maxlength: '500' });
        input.addEventListener('input', function () { local.filters[item[0]] = input.value; });
        group.appendChild(h('label', null, h('span', null, item[1]), input));
      });
      var selectedText = window.getSelection ? String(window.getSelection()) : '';
      if (selectedText.trim()) group.appendChild(action('使用选中文本', function () {
        local.filters.query = selectedText.trim().slice(0, 500); draw();
      }));
      body.appendChild(group);
      body.appendChild(h('div', { class: 'mc-actions' },
        action(local.snapshot ? '重新读取本地歌曲' : '读取本地歌曲', function () {
          local.error = ''; capture.start('/api/music-complete/local/query/start', Object.assign({}, local.filters,
            { sort: 'row_no', direction: 'none', page_size: 50, cursor: '' }));
        }, capture.unknown(), 'capture'),
        action('筛选', function () { queryLocal(true); }, !local.snapshot, 'filter'),
        action('清除筛选', function () { local.filters = {}; local.order = { order: '', asc: true }; if (local.snapshot) queryLocal(true); else draw(); }, false, 'clear-filter')));
      var sortKey = h('select', { class: 'select', 'aria-label': '完整歌曲排序字段' });
      [['row_no', '原始序号'], ['title', '歌曲'], ['singer', '歌手'], ['album', '专辑'], ['date', '日期'],
        ['duration', '时长'], ['track_no', '曲序']].forEach(function (item) {
        sortKey.appendChild(h('option', { value: item[0] }, item[1]));
      });
      sortKey.value = local.order.order || 'row_no';
      sortKey.addEventListener('change', function () {
        ctx.cycleSort(local.order, sortKey.value); if (local.snapshot) queryLocal(true); else draw();
      });
      body.appendChild(h('div', { class: 'mc-actions' }, h('label', null, '排序字段 ', sortKey),
        action(local.order.order ? local.order.asc ? '升序 ↑' : '降序 ↓' : '原始顺序', function () {
          ctx.cycleSort(local.order, sortKey.value); if (local.snapshot) queryLocal(true); else draw();
        }, !local.snapshot, 'cycle-sort')));
      if (!local.result) {
        body.appendChild(h('p', { class: 'small' }, '还未读取本地完整歌曲，点「读取本地歌曲」创建只读快照。'));
        return;
      }
      var result = local.result;
      body.appendChild(h('div', { class: 'small mc-wrap', role: 'status' },
        '来源 ' + value(result.source_total) + ' 首 · 快照 ' + value(result.catalog_total) + ' 首 · 筛选 ' + value(result.total) +
        ' 首 · 已选 ' + local.selected.size + ' 首（跨页保留）'));
      if (!(result.items || []).length) {
        body.appendChild(h('p', { class: 'small' }, result.message || '当前筛选无结果，可清除筛选后重试。'));
      } else {
        table(body, result.items, [
          { key: 'selection', label: '选择', render: function (row) {
            var cb = h('input', { type: 'checkbox', 'aria-label': '选择歌曲 ' + value(row.title) });
            cb.checked = local.selected.has(row.id);
            cb.addEventListener('change', function () { if (cb.checked) local.selected.add(row.id); else local.selected.delete(row.id); draw(); }); return cb;
          } },
          { key: 'title', label: '歌曲', sort: true, render: metadata },
          { key: 'album', label: '专辑 / 日期', sort: true, render: albumMeta },
          { key: 'action', label: '批次', render: function (row) { return action('整本专辑 ' + value(row.album_count) + ' 首', function () {
            createBatch({ snapshot_id: local.snapshot, album_id: row.album_id });
          }, !row.album_id || local.batchUnknown, 'album-batch'); } }
        ]);
      }
      pager(body, local.page, result.total, !!result.has_more,
        function (p) { local.page = p; queryLocal(false); }, function () { local.page += 1; queryLocal(false); });
      body.appendChild(h('div', { class: 'mc-actions' },
        action('选择本页', function () { (result.items || []).forEach(function (r) { local.selected.add(r.id); }); draw(); }),
        action('清空选择', function () { local.selected.clear(); draw(); }, !local.selected.size),
        action('创建所选批次（' + local.selected.size + '）', function () {
          createBatch({ snapshot_id: local.snapshot, ids: Array.from(local.selected) });
        }, !local.selected.size || local.batchUnknown, 'selection-batch')));
    }
    function drawBatch() {
      if (!local.batch) return;
      var result = local.batchResult || local.batch, section = h('section', { class: 'mc-section', 'aria-label': '本地批次' });
      section.appendChild(h('div', { class: 'row-title' }, '本地只读批次 · 共 ' + value(local.batch.total) + ' 首'));
      section.appendChild(h('p', { class: 'small' }, local.batchPage < 0
        ? '以下仅为创建时前 20 首预览；点「读取批次首页」分页查看整份批次。' : '当前展示冻结批次的分页内容，原始顺序和跨页选择不变。'));
      table(section, result.items || [], [{ key: 'title', label: '歌曲 / 歌手', render: metadata },
        { key: 'album', label: '专辑 / 日期', render: albumMeta }]);
      if (local.batchPage < 0) section.appendChild(action('读取批次首页', function () { queryBatch(0); }, false, 'batch-first'));
      else pager(section, local.batchPage, result.total, !!result.has_more, queryBatch, function () { queryBatch(local.batchPage + 1); });
      var platformRow = h('fieldset', { class: 'mc-platforms' }, h('legend', null, '匹配平台'));
      Object.keys(platformNames).forEach(function (platform) {
        var cb = h('input', { type: 'checkbox', 'aria-label': '匹配 ' + platformNames[platform] });
        cb.checked = local.platforms.indexOf(platform) >= 0;
        cb.addEventListener('change', function () {
          local.platforms = cb.checked ? local.platforms.concat(platform) : local.platforms.filter(function (p) { return p !== platform; });
          sync();
        });
        platformRow.appendChild(h('label', null, cb, platformNames[platform]));
      });
      section.appendChild(platformRow);
      section.appendChild(h('div', { class: 'mc-actions' },
        action('开始匹配', function () {
          if (!local.platforms.length) { local.error = '请至少选择一个匹配平台'; draw(); return; }
          local.matchResult = null;
          matchJob.start('/api/music-complete/match/start', { batch_id: local.batch.batch_id, platforms: local.platforms.slice() });
        }, matchJob.unknown(), 'match-start'),
        action('继续匹配', function () {
          matchJob.start('/api/music-complete/match/start', { batch_id: local.match.batch_id,
            platforms: local.match.platforms.slice(), match_id: local.match.match_id });
        }, !local.match || !local.match.can_continue || matchJob.unknown(), 'match-continue')));
      body.appendChild(section);
    }
    function drawMatches() {
      if (!local.match) return;
      var summary = local.match, result = local.matchResult;
      var section = h('section', { class: 'mc-section', 'aria-label': '匹配结果' });
      section.appendChild(h('div', { class: 'row-title' }, '匹配结果'));
      section.appendChild(h('p', { class: 'small mc-wrap' },
        value(summary.message) + ' · 已核对 ' + value(summary.processed_pairs) + ' / ' + value(summary.total_pairs) +
        ' 组。已匹配只表示本次候选相符，不表示全字段或平台曲库完整；未支持的平台会明确显示。'));
      if (!result) section.appendChild(action('读取结果页', function () { queryMatches(0); }, false, 'match-read'));
      else {
        var labels = { matched: '已匹配', candidates: '待核对候选', no_match: '未匹配', unsupported: '未支持', unavailable: '暂不可用' };
        (result.items || []).forEach(function (row) {
          var card = h('article', { class: 'mc-match-item' }, h('div', { class: 'row-title mc-wrap' }, value(row.title)),
            h('div', { class: 'small mc-wrap' }, value(row.singer) + ' · ' + value(row.album)));
          Object.keys(row.platforms || {}).forEach(function (platform) {
            var item = row.platforms[platform];
            card.appendChild(h('div', { class: 'mc-match-platform mc-wrap' },
              h('strong', null, platformNames[platform] || platform), ' · ' + (labels[item.status] || value(item.status)),
              h('div', { class: 'small' }, value(item.message))));
            (item.items || []).forEach(function (candidate) {
              var song = candidate.song || {};
              var line = h('div', { class: 'mc-candidate mc-wrap' }, value(song.title) + ' · ' + value(song.singer) + ' · ' + value(song.album),
                h('div', { class: 'small' }, '时长 ' + value(song.duration) + ' · 来源 ' + value(item.source) + ' · 基础元数据'));
              line.appendChild(action('查看单曲', function () {
                if (current() && ctx.onSelectSong) ctx.onSelectSong({ platform: platform, song_id: song.id });
              }, !song.id || !platformNames[platform], 'select-song'));
              card.appendChild(line);
            });
          });
          section.appendChild(card);
        });
        pager(section, Math.floor(local.matchOffset / 20), result.result_total, !!result.has_more,
          function (p) { queryMatches(p * 20); }, function () { queryMatches(result.next_offset); });
      }
      body.appendChild(section);
    }
    function draw() {
      if (!current() && host.isConnected) return;
      body.replaceChildren();
      if (local.error) body.appendChild(h('div', { class: 'mc-error', role: 'alert' }, local.error));
      drawLocal(); drawBatch(); drawMatches(); sync();
    }
    button.addEventListener('click', function () {
      local.opened = !local.opened; host.hidden = !visible || !local.opened; draw();
    });
    local.notify = function () { if (current()) draw(); };
    draw();
    return { button: button, host: host,
      setVisible: function (next) { visible = !!next; button.hidden = !visible; host.hidden = !visible || !local.opened; sync(); },
      refreshContext: function () { sync(); if (local.opened) draw(); } };
  };
}());
