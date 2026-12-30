(function () {
  'use strict';
  var saved = null;

  function renderTcdocCloudMapping(host, helpers, state) {
    var h = helpers.h, api = helpers.api, post = helpers.post, toast = helpers.toast;
    var c = state.cloud || (state.cloud = {
      session: '', tab: 'official', fields: [], visible: [], selected: new Set(),
      drafts: {}, page: 1, query: '', order: { order: '', asc: true },
      preview: '', previewMode: '', plans: [], needsRefresh: false,
      undoAvailable: false, undoRecords: 0, undoFields: 0, job: '', action: '', result: ''
    });
    var busy = !!c.job, serial = 0, rows = [], observing = '';
    var view = { host: host, observe: observeJob, render: renderState };
    c.view = view;
    var target = h('select', { class: 'select', 'aria-label': '目标工作表' },
      h('option', { value: 'official', selected: c.tab === 'official' }, '官方动态'),
      h('option', { value: 'live', selected: c.tab === 'live' }, '直播记录'));
    var search = h('input', { class: 'input', type: 'search',
      placeholder: '搜索记录 ID 或字段内容', value: c.query, style: 'min-width:220px' });
    var refresh = h('button', { class: 'btn', type: 'button' }, '刷新云端');
    var status = h('span', { class: 'muted small' }, c.result || '');
    var columns = h('details', { open: true, style: 'margin-top:8px' },
      h('summary', { class: 'small' }, '选择显示列'));
    var tableHost = h('div'), paging = h('div', { class: 'pager' });
    var previewHost = h('div'), jobHost = h('div');
    view.jobHost = jobHost;
    var selection = h('span', { class: 'small', role: 'status' });
    var clear = h('button', { class: 'btn', type: 'button' }, '取消勾选');
    var discardBtn = h('button', { class: 'btn', type: 'button',
      title: '撤销当前子表全部未回写草稿，包括未勾选及筛选外的记录' }, '撤销草稿');
    var undoBtn = h('button', { class: 'btn', type: 'button',
      title: '预览并恢复本次会话最近一次已核验回写的旧值；重新连接或切换子表后失效' }, '撤销回写');
    var previewBtn = h('button', { class: 'btn primary', type: 'button' }, '预览并回写');

    function message(text, kind) {
      status.className = kind === 'error' ? 'error small' : 'muted small';
      status.textContent = text || ''; c.result = text || ''; c.resultError = kind === 'error';
    }
    function currentView() { return c.view && c.view.host.isConnected && c.view.jobHost.isConnected ? c.view : null; }
    function isCurrentView() { return currentView() === view; }
    function renderState() {
      message(c.result, c.resultError ? 'error' : '');
      drawPreview(); drawTable(); update();
    }
    function hasDrafts() { return Object.keys(c.drafts).some(function (rid) {
      return Object.keys(c.drafts[rid] || {}).length > 0;
    }); }
    function hasSelectedDrafts() { return Array.from(c.selected).some(function (rid) {
      return Object.keys(c.drafts[rid] || {}).length > 0;
    }); }
    function confirmDraftDiscard(action) {
      return !hasDrafts() || window.confirm(action + '会清除尚未回写的云端修改草稿，继续吗？');
    }
    function invalidatePreview() {
      c.preview = ''; c.previewMode = ''; c.plans = []; drawPreview();
    }
    function undoInfo(result) {
      c.undoAvailable = !!result.undo_available;
      c.undoRecords = result.undo_records || 0; c.undoFields = result.undo_fields || 0;
    }
    function refreshCloud() {
      if (!confirmDraftDiscard('刷新')) return;
      run('refresh', { tab: c.tab, session: c.session });
    }
    function update() {
      busy = !!c.job;
      target.disabled = busy; search.disabled = busy; refresh.disabled = busy;
      clear.disabled = busy || !c.selected.size;
      discardBtn.disabled = busy || !hasDrafts();
      undoBtn.disabled = busy || c.needsRefresh || !c.undoAvailable || hasDrafts();
      undoBtn.title = hasDrafts() ? '请先回写或撤销未回写草稿，再撤销上次回写'
        : '预览并恢复本次会话最近一次已核验回写的旧值；重新连接或切换子表后失效';
      previewBtn.disabled = busy || c.needsRefresh || !c.selected.size || !hasSelectedDrafts();
      selection.textContent = '已选择 ' + c.selected.size + ' 条 · 未回写草稿 ' +
        Object.keys(c.drafts).reduce(function (sum, key) { return sum + Object.keys(c.drafts[key]).length; }, 0) +
        ' 项' + (c.undoAvailable ? ' · 可撤销回写 ' + c.undoRecords + ' 条 / ' + c.undoFields + ' 项' : '') +
        (c.needsRefresh ? ' · 请先刷新' : '');
      previewBtn.textContent = '预览并回写（' + c.selected.size + ' 条）';
      columns.querySelectorAll('input').forEach(function (input) { input.disabled = busy; });
      tableHost.querySelectorAll('input,button').forEach(function (input) { input.disabled = busy; });
      previewHost.querySelectorAll('button').forEach(function (button) { button.disabled = busy; });
    }
    function run(action, payload) {
      if (c.job) return;
      serial += 1;
      var request = (c.request || 0) + 1; c.request = request;
      c.job = 'pending'; c.action = action; update(); message('正在处理…');
      post('/api/tcdoc/mapping/cloud/' + action, payload).then(function (result) {
        if (c.request !== request || c.job !== 'pending') return;
        if (!result || !result.job) throw new Error('未取得任务编号，请先核对云端状态');
        c.job = result.job;
        var active = currentView(); if (active) active.observe();
      }).catch(function (error) {
        if (c.request !== request || c.job !== 'pending') return;
        c.job = ''; c.result = error.message; c.resultError = true;
        if (action === 'apply') {
          c.preview = ''; c.previewMode = ''; c.plans = []; c.needsRefresh = true;
        }
        var active = currentView(); if (active) active.render();
      });
    }
    function observeJob() {
      var action = c.action, watchedJob = c.job, handled = false;
      if (!isCurrentView() || !watchedJob || watchedJob === 'pending' || observing === watchedJob) return;
      observing = watchedJob;
      function completed(job) {
        if (handled || !isCurrentView() || c.job !== watchedJob) return;
        handled = true;
        serial += 1; c.job = '';
        var result = job.result || {};
        if (result.cancelled && action !== 'apply') { invalidatePreview(); message('任务已取消，可重新操作'); update(); return; }
        if (action === 'schema' || action === 'refresh') {
          c.session = result.session || ''; c.fields = result.fields || [];
          c.visible = c.visible.filter(function (id) {
            return c.fields.some(function (field) { return field.id === id; });
          });
          if (!c.visible.length) c.visible = c.fields.slice(0, 8).map(function (field) { return field.id; });
          c.selected.clear(); c.drafts = {}; invalidatePreview(); c.page = 1; undoInfo(result);
          c.needsRefresh = false;
          message((result.target || '云端数据') + ' · 已读取 ' + (result.total || 0) + ' 条');
          drawColumns(); loadRows();
        } else if (action === 'preview') {
          if (result.error) message(result.error, 'error');
          else { c.preview = result.preview || ''; c.previewMode = result.mode || 'edit';
            c.plans = result.plans || []; undoInfo(result); drawPreview();
            message(c.previewMode === 'undo' ? '已生成撤销回写预览，请核对旧值后确认' : '已生成回写预览，请核对后确认'); }
        } else if (action === 'apply') {
          if (typeof result.updated !== 'number' && !result.error && !result.unknown_record_outcome) {
            invalidatePreview(); c.needsRefresh = true;
            message('未取得可核对的回写回执；请先核对云端记录，再刷新后操作', 'error');
            update(); return;
          }
          (result.record_ids || []).forEach(function (rid) { delete c.drafts[rid]; c.selected.delete(rid); });
          var restored = result.mode === 'undo';
          invalidatePreview(); undoInfo(result); c.needsRefresh = !!(result.needs_refresh || result.updated ||
            result.unknown_record_outcome || result.error);
          drawPreview(); drawTable();
          if (result.error || result.unknown_record_outcome) {
            message(result.error || '回写结果不明，请先人工核对，再刷新云端记录', 'error');
          } else {
            message(result.summary || (restored ? '撤销回写已完成，已读回核对' : '回写已完成，已读回核对'));
            if (c.needsRefresh && (!hasDrafts() || confirmDraftDiscard('刷新'))) {
              run('refresh', { tab: c.tab, session: c.session });
            } else if (c.needsRefresh) {
              message('回写已完成；刷新前无法继续回写，未回写草稿仍保留。');
            }
          }
        }
        update();
      }
      helpers.watchJob(jobHost, watchedJob, completed, { cancelable: true, indeterminate: true, onSettled: function (job) {
        if (!isCurrentView() || (!handled && c.job !== watchedJob)) return;
        if (!handled && action === 'apply' && job.result) completed(job);
        if (c.job === watchedJob) c.job = '';
        if (!handled && action === 'apply') {
          invalidatePreview(); c.needsRefresh = true;
        }
        if (!handled && job.status === 'error') message(job.error || '任务未能完成，请重新预览后重试', 'error');
        if (!handled && job.status === 'cancelled') message('任务已取消，可重新操作');
        update();
      }});
    }
    function drawColumns() {
      columns.querySelectorAll('label').forEach(function (node) { node.remove(); });
      c.fields.forEach(function (field) {
        var check = h('input', { type: 'checkbox', checked: c.visible.indexOf(field.id) >= 0 });
        check.addEventListener('change', function () {
          c.visible = check.checked ? c.visible.concat(field.id) : c.visible.filter(function (id) { return id !== field.id; });
          if (!c.visible.length) { check.checked = true; c.visible = [field.id]; toast('至少保留一列显示', 'info'); return; }
          drawTable();
        });
        columns.appendChild(h('label', { class: 'small', style: 'display:inline-flex;gap:4px;margin:6px 12px 0 0' }, check, field.name + ' · ' + field.type));
      });
      update();
    }
    function loadRows() {
      if (!c.session) { drawTable(); return; }
      var request = ++serial;
      api('/api/tcdoc/mapping/cloud/rows?session=' + encodeURIComponent(c.session)
        + '&page=' + c.page + '&query=' + encodeURIComponent(c.query)
        + '&sort_column=' + encodeURIComponent(c.order.order)
        + '&direction=' + (c.order.order ? (c.order.asc ? 'asc' : 'desc') : '')
        + '&visible=' + encodeURIComponent(c.visible.join(','))).then(function (result) {
        if (!isCurrentView() || request !== serial) return;
        rows = result.rows || []; c.page = result.page || 1;
        c.needsRefresh = !!result.needs_refresh;
        undoInfo(result);
        drawTable();
        helpers.pager(paging, result.page, result.pages, result.total, function (page) { c.page = page; loadRows(); });
      }).catch(function (error) { if (isCurrentView() && request === serial) message(error.message, 'error'); });
    }
    function drawTable() {
      if (!c.session) { tableHost.replaceChildren(helpers.empty('正在读取云端数据，或请点击刷新云端。')); return; }
      if (!rows.length) { tableHost.replaceChildren(helpers.empty('当前筛选没有记录。')); return; }
      var fieldsById = {}; c.fields.forEach(function (field) { fieldsById[field.id] = field; });
      var shown = c.visible.map(function (id) { return fieldsById[id]; }).filter(Boolean);
      var head = h('tr', null, h('th', null, ''));
      var body = h('tbody');
      function header(key, title) {
        var th = h('th', { class: 'sortable', tabIndex: 0,
          'aria-sort': c.order.order === key ? (c.order.asc ? 'ascending' : 'descending') : 'none' },
          title + (c.order.order === key ? (c.order.asc ? ' ↑' : ' ↓') : ''));
        function change() { helpers.cycleSort(c.order, key); c.page = 1; loadRows(); }
        th.addEventListener('click', change); th.addEventListener('keydown', function (event) {
          if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); change(); }
        }); return th;
      }
      head.appendChild(header('record_id', 'recordID'));
      shown.forEach(function (field) { head.appendChild(header(field.id, field.name)); });
      rows.forEach(function (row) {
        var tr = h('tr');
        var cb = h('input', { type: 'checkbox', checked: c.selected.has(row.record_id),
          'aria-label': '选择 ' + row.record_id });
        cb.addEventListener('change', function () {
          if (busy) return;
          if (cb.checked) c.selected.add(row.record_id); else c.selected.delete(row.record_id);
          invalidatePreview(); update();
        });
        tr.appendChild(h('td', null, cb));
        tr.appendChild(h('td', { class: 'ellipsis', title: row.record_id }, row.record_id));
        shown.forEach(function (field) {
          var original = row.values[field.id] || '';
          var value = c.drafts[row.record_id] && c.drafts[row.record_id][field.id] !== undefined
            ? c.drafts[row.record_id][field.id] : original;
          var cell = h('td', { class: 'ellipsis', title: value || original }, value || '-');
          if (c.drafts[row.record_id] && c.drafts[row.record_id][field.id] !== undefined) cell.className += ' changed';
          if (field.editable) cell.addEventListener('dblclick', function () {
            if (c.needsRefresh) { toast('请先刷新云端记录，再继续编辑', 'info'); return; }
            if (busy) return;
            var next = window.prompt('编辑「' + field.name + '」', value);
            if (next === null) return;
            c.drafts[row.record_id] = c.drafts[row.record_id] || {};
            if (next === original) delete c.drafts[row.record_id][field.id]; else c.drafts[row.record_id][field.id] = next;
            if (!Object.keys(c.drafts[row.record_id]).length) delete c.drafts[row.record_id];
            invalidatePreview(); drawTable(); update();
          });
          tr.appendChild(cell);
        });
        body.appendChild(tr);
      });
      tableHost.replaceChildren(h('div', { class: 'table-wrap' }, h('table', { class: 'db-table' }, h('thead', null, head), body)));
      update();
    }
    function drawPreview() {
      if (!c.plans.length) { previewHost.replaceChildren(); return; }
      var lines = []; c.plans.forEach(function (plan) {
        lines.push('记录 ID：' + plan.record_id);
        (plan.changes || []).forEach(function (change) { lines.push(change.field + '：' + (change.remote || '空') + ' → ' + (change.local || '空')); });
        lines.push('');
      });
      var undo = c.previewMode === 'undo';
      var confirm = h('button', { class: 'btn primary', type: 'button' }, undo ? '确认撤销回写' : '确认回写');
      confirm.addEventListener('click', function () {
        if (busy || !c.preview || !c.plans.length) return;
        if (!window.confirm('确认将预览中的 ' + c.plans.length + ' 条记录' + (undo ? '恢复为回写前的旧值' : '逐条回写云端') + '吗？\n\n提交前会核对当前值，写入后会读回核对；结果不明时不会自动重试。')) return;
        run('apply', { session: c.session, preview: c.preview, mode: c.previewMode, confirmed: true });
      });
      previewHost.replaceChildren(h('div', { class: 'card', style: 'margin-top:12px' },
        h('div', { class: 'card-title' }, undo ? '撤销回写预览' : '回写预览'), h('pre', { class: 'small', style: 'white-space:pre-wrap;max-height:260px;overflow:auto' }, lines.join('\n')), confirm));
    }
    target.addEventListener('change', function () {
      var nextTab = target.value;
      if (nextTab !== c.tab && !confirmDraftDiscard('切换子表')) {
        target.value = c.tab; return;
      }
      var previousSession = c.session;
      c.tab = nextTab; c.session = ''; c.fields = []; c.visible = []; c.selected.clear();
      c.drafts = {}; invalidatePreview(); c.needsRefresh = false; undoInfo({});
      drawColumns(); drawTable(); run('schema', { tab: c.tab, session: previousSession });
    });
    search.addEventListener('input', function () { c.query = search.value; c.page = 1; loadRows(); });
    refresh.addEventListener('click', refreshCloud);
    clear.addEventListener('click', function () {
      if (busy) return;
      c.selected.clear(); invalidatePreview(); drawTable(); update();
    });
    discardBtn.addEventListener('click', function () {
      if (busy || !hasDrafts()) return;
      if (!window.confirm('撤销当前子表全部未回写草稿？包括未勾选、其他页和筛选外的草稿；云端数据保持原值。')) return;
      c.drafts = {}; invalidatePreview(); drawTable(); update(); message('已撤销全部未回写草稿');
    });
    undoBtn.addEventListener('click', function () {
      if (busy || c.needsRefresh || !c.undoAvailable) return;
      if (hasDrafts()) { toast('请先回写或撤销未回写草稿，再撤销上次回写', 'info'); return; }
      invalidatePreview(); run('preview', { session: c.session, mode: 'undo' });
    });
    previewBtn.addEventListener('click', function () {
      if (c.needsRefresh) { message('请先刷新云端记录，再预览回写', 'error'); return; }
      var updates = Array.from(c.selected).filter(function (rid) {
        return Object.keys(c.drafts[rid] || {}).length > 0;
      }).map(function (rid) { return { record_id: rid, values: c.drafts[rid] }; });
      if (!updates.length) { toast('请先选择含有修改草稿的记录', 'info'); return; }
      invalidatePreview(); run('preview', { session: c.session, mode: 'edit', updates: updates });
    });
    host.replaceChildren(
      h('div', { class: 'card' },
        h('div', { class: 'toolbar', style: 'flex-wrap:wrap;gap:8px' },
          h('span', { class: 'muted small' }, '目标工作表'), target,
          h('span', { style: 'flex:1' }), refresh),
        h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap;gap:8px' }, search, status),
        columns, jobHost),
      h('div', { class: 'card' }, tableHost, paging,
        h('div', { class: 'toolbar', style: 'margin-top:12px;flex-wrap:wrap;gap:8px' }, selection, clear, discardBtn, undoBtn,
          h('span', { style: 'flex:1' }), previewBtn)), previewHost);
    drawColumns(); drawPreview(); update();
    if (c.job) observeJob();
    else if (!c.session) run('schema', { tab: c.tab });
    else loadRows();
  }

  window.renderTcdocMapping = function (host, helpers) {
    var state = saved || (saved = { cloud: null });
    renderTcdocCloudMapping(host, helpers, state);
  };
})();
