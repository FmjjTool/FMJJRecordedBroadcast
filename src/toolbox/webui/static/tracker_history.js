(function () {
  'use strict';
  var sessions = {}, HEX = /^[0-9a-f]{64}$/, ID = /^acc_[0-9a-f]{12}$/, JOB = /^[0-9a-f]{12}$/;
  function object(value) { return value && typeof value === 'object' && !Array.isArray(value); }
  function text(value, max) {
    if (value == null || (typeof value === 'number' && !Number.isFinite(value))) return '—';
    if (['string', 'number', 'boolean'].indexOf(typeof value) < 0) return '—';
    return String(value).replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, '').slice(0, max || 12000);
  }
  var NOT_STARTED = {
    selection_invalid: '本次账号选择或清单暂无法核实，请等待现有采集结束，或刷新列表并核对配置后重新确认。',
    service_unavailable: '任务服务暂不可用，请稍后刷新并重新确认。',
    category_busy: '同类采集仍在进行，请等待任务结束后重新确认。'
  };
  function notStarted(value) {
    return object(value) && Object.keys(value).sort().join(',') === 'operation,reason,status,submitted,version'
      && value.version === 1 && value.operation === 'tracker_collect_one' && value.status === 'not_started'
      && value.submitted === false && typeof value.reason === 'string' && Object.prototype.hasOwnProperty.call(NOT_STARTED, value.reason);
  }
  function binding(row) { return object(row) && typeof row.id === 'string' && ID.test(row.id) && typeof row.revision === 'string' && HEX.test(row.revision); }
  window.createTrackerHistory = function (options) {
    var h = options.h, api = options.api, post = options.post, kind = options.kind;
    var markerKey = 'webui-tracker-one-v1-' + kind, session = sessions[kind];
    if (!session) {
      session = sessions[kind] = { task: null };
      try {
        var raw = sessionStorage.getItem(markerKey);
        if (raw !== null) {
          var marker = JSON.parse(raw);
          var known = object(marker) && marker.v === 1 && typeof marker.id === 'string' && ID.test(marker.id)
            && typeof marker.revision === 'string' && HEX.test(marker.revision)
            && typeof marker.job === 'string' && JOB.test(marker.job);
          session.task = { phase: known ? 'running' : 'unknown', job: known ? marker.job : '',
            id: known ? marker.id : '', revision: known ? marker.revision : '' };
        }
      } catch (_error) { session.task = { phase: 'unknown', job: '', id: '', revision: '' }; }
    }
    var timer = null, dialog = null, host = options.host, current = options.current;
    function active() { return !!session.task && session.task.phase !== 'settled' && session.task.phase !== 'not_started'; }
    function blocked() { return active() || !!dialog || options.externalBusy(); }
    function sync() { if (current()) options.changed(); }
    function remember(task) {
      try { sessionStorage.setItem(markerKey, JSON.stringify({ v: 1, job: task.job || '', id: task.id || '', revision: task.revision || '' })); return true; }
      catch (_error) { return false; }
    }
    function forget() { try { sessionStorage.removeItem(markerKey); } catch (_error) {} }
    function historyValue(value) {
      var content = text(value, Infinity);
      if (content.length <= 600) return h('span', {}, content);
      var full = null, action = h('span', { class: 'small' }, '展开全文（共 ' + content.length + ' 字）');
      var details = h('details', { class: 'tracker-history-value', style: 'min-width:0;max-width:100%' },
        h('summary', { style: 'overflow-wrap:anywhere;white-space:normal' },
          h('span', { style: 'display:block;max-height:6rem;overflow:hidden;white-space:pre-wrap' }, content.slice(0, 600) + '…'), action));
      details.addEventListener('toggle', function () {
        action.textContent = (details.open ? '收起全文' : '展开全文') + '（共 ' + content.length + ' 字）';
        if (details.open && !full) {
          full = h('div', { 'data-history-full': '', style: 'max-height:16rem;overflow:auto;overflow-wrap:anywhere;white-space:pre-wrap' });
          full.textContent = content; details.appendChild(full);
        } else if (!details.open && full) { full.remove(); full = null; }
      }); return details;
    }
    function receipt(task) {
      var data = object(task.result) ? task.result : {}, rows = Array.isArray(data.results) ? data.results : [];
      var box = h('div', { class: 'card tracker-one-receipt', 'data-tracker-receipt': '' });
      var verified = rows.length === 1 && object(rows[0]) && rows[0].id === task.id && rows[0].verified === true
        && ['saved', 'noop'].indexOf(rows[0].status) >= 0;
      var complete = task.status === 'done' && data.failed === 0 && data.needs_review === 0 && verified;
      box.appendChild(h('div', { class: 'row-title' }, complete ? '单账号抓取已完成'
        : task.status === 'cancelled' ? '单账号抓取已取消，已完成部分保留' : '单账号抓取未完整完成，请核对明细'));
      box.appendChild(h('div', {}, text(data.summary || '任务已结束，请刷新此账号历史核对保存结果。', 1500)));
      var labels = { saved: '已保存', noop: '已跳过（记录未变化）', failed: '失败', cancelled: '已取消', needs_review: '待核对' };
      rows.slice(0, 20).forEach(function (row) {
        if (!object(row)) return;
        box.appendChild(h('div', { class: 'small' }, text(row.name, 128) + ' · '
          + (row.id === task.id ? labels[row.status] || '待核对' : '账号回执不匹配')
          + (row.saved === null ? ' · 保存结果未确认' : '')
          + (row.live ? ' · 直播历史：' + text(row.live.summary || (row.live.ok ? '已完成' : '请核对抓取结果'), 800) : '')));
      }); return box;
    }
    function draw() {
      if (!current()) return;
      clearTimeout(timer); host.replaceChildren();
      var task = session.task;
      if (!task) { sync(); return; }
      if (task.phase === 'not_started') {
        host.appendChild(h('div', { class: 'card tracker-one-receipt', 'data-tracker-not-started': '' },
          h('div', { class: 'row-title' }, '本次单账号抓取未开始'), h('div', {}, NOT_STARTED[task.reason])));
        sync(); return;
      }
      if (task.phase === 'settled') { host.appendChild(receipt(task)); sync(); return; }
      var box = h('div', { class: 'job tracker-one-job', 'data-tracker-status': '', 'aria-live': 'polite' });
      if (task.phase === 'unknown') {
        box.appendChild(h('div', {}, '单账号抓取提交结果不确定，可能已经开始。已锁定重复提交；请先刷新账号历史或在任务页核对。'));
        box.appendChild(h('div', { class: 'muted small' }, '未取得可核实的任务编号，页面不会自动重发请求。'));
      } else {
        box.appendChild(h('div', {}, task.pollError || task.message || (task.phase === 'submitting' ? '正在提交单账号抓取…' : '单账号抓取进行中')));
        var bar = h('div', { class: 'progress is-indeterminate', role: 'progressbar', 'aria-label': '单账号抓取进度' }, h('i', { style: 'width:35%' }));
        if (Number.isFinite(task.progress)) { bar.classList.remove('is-indeterminate'); bar.firstChild.style.width = Math.round(Math.max(0, Math.min(1, task.progress)) * 100) + '%'; }
        box.appendChild(bar);
        if (task.phase === 'running') {
          box.appendChild(h('div', { class: 'muted small' }, '任务编号：' + task.job));
          var cancel = h('button', { class: 'btn', type: 'button', disabled: !!task.cancelRequested }, task.cancelRequested ? '取消中…' : '取消任务');
          cancel.addEventListener('click', function () {
            if (!current() || task !== session.task || task.cancelRequested) return;
            task.cancelRequested = true; draw();
            post('/api/jobs/' + task.job + '/cancel', {}).then(function () { poll(task); }).catch(function () {
              if (task !== session.task) return;
              task.pollError = '取消结果未确认，请重新读取任务状态；不会自动重发取消请求。'; draw();
            });
          });
          box.appendChild(h('div', { class: 'toolbar' }, cancel, h('button', { class: 'btn', type: 'button', onclick: function () { poll(task); } }, '重新读取任务状态')));
          if (task.logs) box.appendChild(h('pre', { class: 'job-log' }, task.logs));
        }
      } host.appendChild(box); sync();
    }
    function poll(task) {
      if (!current() || session.task !== task || task.phase !== 'running' || task.polling) return;
      clearTimeout(timer); task.polling = true; var sequence = task.sequence = (task.sequence || 0) + 1;
      api('/api/jobs/' + task.job).then(function (job) {
        if (session.task !== task || sequence !== task.sequence) return;
        task.polling = false;
        if (!object(job) || job.id !== task.job || job.kind !== 'tracker_collect_one'
            || ['pending', 'queued', 'running', 'done', 'error', 'cancelled'].indexOf(job.status) < 0) throw new Error('任务回执不匹配');
        task.pollError = ''; task.message = text(job.message, 1500); task.progress = job.progress;
        task.logs = Array.isArray(job.logs) ? job.logs.slice(-100).map(function (line) { return text(line, 2000); }).join('\n') : '';
        if (['done', 'error', 'cancelled'].indexOf(job.status) >= 0) { task.phase = 'settled'; task.status = job.status; task.result = job.result; forget(); }
        if (!current()) return;
        draw(); if (task.phase === 'running') timer = setTimeout(function () { poll(task); }, 700);
      }).catch(function () {
        if (session.task !== task || sequence !== task.sequence) return;
        task.polling = false; task.pollError = '读取单账号任务状态失败，任务可能仍在进行。请重新读取，页面不会重发抓取。'; draw();
      });
    }
    function submit(row) {
      var task = { phase: 'submitting', job: '', id: row.id, revision: row.revision };
      if (!remember(task)) { host.replaceChildren(h('div', { class: 'error' }, '单账号抓取未提交：无法保留会话状态，请允许会话存储后重试。')); return; }
      session.task = task; draw();
      post('/api/trackers/collect-one', { kind: kind, id: row.id, revision: row.revision }).then(function (result) {
        if (session.task !== task) return;
        if (notStarted(result)) {
          task.phase = 'not_started'; task.reason = result.reason; forget();
          if (session.view && session.view.current()) session.view.draw();
          return;
        }
        if (!object(result) || Object.keys(result).length !== 1 || typeof result.job !== 'string' || !JOB.test(result.job)) throw new Error('任务编号不可核实');
        task.job = result.job; task.phase = 'running'; remember(task);
        if (session.view && session.view.current()) { session.view.draw(); session.view.poll(task); }
      }).catch(function () {
        if (session.task !== task) return; task.phase = 'unknown'; remember(task);
        if (session.view && session.view.current()) session.view.draw();
      });
    }
    function start(row) {
      if (!current() || blocked() || !binding(row)) return;
      var target = { id: row.id, revision: row.revision };
      var box = h('dialog', { class: 'tracker-confirm', 'aria-label': '抓取单个账号' });
      var cancel = h('button', { class: 'btn', type: 'button', autofocus: true }, '取消');
      var proceed = h('button', { class: 'btn primary', type: 'button' }, '开始抓取');
      box.appendChild(h('div', { class: 'row-title' }, '抓取「' + text(row.name, 128) + '」'));
      box.appendChild(h('p', {}, '仅抓取此' + (kind === 'music' ? '音乐' : '网媒') + '账号（' + text(row.platform_name || row.platform, 80) + '）的指标并保存到同一账号历史。已有记录保留。'
        + (kind === 'media' && row.platform === 'douyin' ? '此抖音账号同时抓取直播历史。' : '')));
      box.appendChild(h('div', { class: 'toolbar' }, cancel, proceed)); dialog = box; sync();
      function close() { box.close(); box.remove(); dialog = null; sync(); }
      cancel.addEventListener('click', close);
      box.addEventListener('cancel', function (event) { event.preventDefault(); close(); });
      box.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); close(); } });
      proceed.addEventListener('click', function () {
        if (!current() || active() || options.externalBusy()) { close(); return; }
        proceed.disabled = true; close(); submit(target);
      }); options.page.appendChild(box); box.showModal(); cancel.focus();
    }
    function toggleHistory(host, row) {
      if (host._trackerHistory) { host._trackerHistory.close(); return; }
      var live = true, sequence = 0, offset = 0, limit = 200, historyRevision = '';
      var order = { order: '', asc: true }, weights = [], selectedMetric = null, data = null, shown = 20;
      host._trackerHistory = { close: function () { live = false; sequence++; host.replaceChildren(); delete host._trackerHistory; } };
      function here() { return live && current() && host.isConnected; }
      function failure(message) {
        if (!here()) return;
        host.replaceChildren(h('div', { class: 'error', role: 'alert' }, '读取账号历史失败：' + text(message, 1500) + '。请刷新第一页重试。'),
          h('button', { class: 'btn', type: 'button', onclick: function () { offset = 0; historyRevision = ''; read(); } }, '刷新第一页'));
      }
      function validPage(value) {
        return object(value) && value.complete === true && value.kind === kind && value.id === row.id && value.revision === row.revision
          && typeof value.history_revision === 'string' && HEX.test(value.history_revision) && (!historyRevision || historyRevision === value.history_revision)
          && Number.isInteger(value.total) && value.total >= 0 && value.total <= 20000
          && value.offset === offset && value.limit === limit && Array.isArray(value.rows) && value.rows.length <= limit
          && value.rows.length === Math.min(limit, Math.max(0, value.total - offset))
          && Array.isArray(value.columns) && value.columns.length > 0 && value.columns.length <= 32
          && value.columns.every(function (column) { return object(column) && typeof column.key === 'string' && /^[a-z][a-z0-9_]{0,40}$/.test(column.key) && typeof column.label === 'string' && column.label.length <= 80; })
          && new Set(value.columns.map(function (column) { return column.key; })).size === value.columns.length
          && value.rows.every(function (record) { return object(record) && object(record.display) && object(record.values) && Array.isArray(record.changes) && record.changes.length <= 40; });
      }
      function read() {
        if (!here()) return;
        if (!binding(row)) { failure('账号绑定不可用，请刷新账号列表'); return; }
        var serial = ++sequence; host.replaceChildren(h('div', { class: 'loading' }, '正在读取完整历史…'));
        var url = '/api/trackers/' + kind + '/history?id=' + encodeURIComponent(row.id) + '&revision=' + row.revision
          + '&limit=' + limit + '&offset=' + offset + '&sort=' + order.order + '&direction=' + (order.order ? order.asc ? 'asc' : 'desc' : '')
          + (historyRevision ? '&history_revision=' + historyRevision : '');
        api(url).then(function (value) {
          if (!here() || serial !== sequence) return;
          if (!validPage(value)) throw new Error('历史分页回执不可核实');
          data = value; historyRevision = value.history_revision; shown = 20; drawHistory();
        }).catch(function (error) { if (here() && serial === sequence) failure(error.message); });
      }
      function changesCell(record) {
        var cell = h('div', { class: 'tracker-change-list' });
        if (record.error === true) cell.appendChild(h('span', { class: 'error' }, '该次采集失败，指标不可核实。'));
        else if (!record.changes.length) cell.appendChild(h('span', { class: 'muted' }, '无增减或变化'));
        record.changes.forEach(function (change) {
          if (!object(change)) return;
          var direction = ['up', 'down', 'note'].indexOf(change.direction) >= 0 ? change.direction : 'note';
          var delta = typeof change.delta === 'number' && Number.isFinite(change.delta) ? '（' + (change.delta > 0 ? '+' : '') + change.delta + '）' : '';
          var line = h('div', { class: 'tracker-change ' + direction });
          if (change.previous == null && change.current == null) line.appendChild(h('span', {}, text(change.text, 1500)));
          else {
            line.appendChild(h('span', {}, text(change.label || change.field, 80) + '：'));
            line.appendChild(historyValue(change.previous)); line.appendChild(h('span', {}, ' → '));
            line.appendChild(historyValue(change.current)); line.appendChild(h('span', {}, delta));
          } cell.appendChild(line);
        }); return cell;
      }
      function drawHistory() {
        if (!here() || !data) return;
        var metricColumns = data.columns.filter(function (column) { return column.key !== 'time' && column.key !== 'changes'; });
        if (selectedMetric === null) selectedMetric = data.columns.length > 5 && host.clientWidth < 680 && metricColumns.length ? metricColumns[0].key : '';
        var columns = data.columns.filter(function (column) { return !selectedMetric || column.key === 'time' || column.key === selectedMetric || column.key === 'changes'; });
        var selector = h('select', { class: 'select', 'aria-label': '显示历史指标' }, h('option', { value: '' }, '全部指标'));
        metricColumns.forEach(function (column) { selector.appendChild(h('option', { value: column.key }, column.label)); }); selector.value = selectedMetric;
        selector.addEventListener('change', function () { selectedMetric = selector.value; weights = []; drawHistory(); });
        selector.addEventListener('wheel', function () { selector.blur(); });
        var head = h('tr'), tbody = h('tbody');
        columns.forEach(function (column) {
          var sorted = order.order === column.key;
          var button = h('button', { class: 'btn ghost mini', type: 'button', 'data-history-sort': column.key, title: text(column.label, 80) + '：升序、降序、默认顺序' }, text(column.label, 80) + (sorted ? order.asc ? ' ↑' : ' ↓' : ''));
          button.addEventListener('click', function () { options.cycleSort(order, column.key); offset = 0; read(); });
          head.appendChild(h('th', { 'aria-sort': sorted ? order.asc ? 'ascending' : 'descending' : 'none' }, button));
        });
        data.rows.slice(0, shown).forEach(function (record) {
          var tr = h('tr'); columns.forEach(function (column) {
            var value = text(record.display[column.key], Infinity);
            var td = h('td', { 'data-label': text(column.label, 80), title: column.key === 'changes' || value.length > 600 ? '' : value });
            td.appendChild(column.key === 'changes' ? changesCell(record) : historyValue(value)); tr.appendChild(td);
          }); tbody.appendChild(tr);
        });
        var table = h('table', { class: 'db-table tracker-history-table', 'aria-label': text(row.name, 128) + '指标历史' }, h('thead', {}, head), tbody);
        var pages = Math.max(1, Math.ceil(data.total / limit)), page = Math.floor(offset / limit) + 1;
        var footer = h('div', { class: 'toolbar tracker-history-footer' }, h('span', { class: 'muted small', 'data-history-page': '' }, '第 ' + page + ' / ' + pages + ' 页 · 共 ' + data.total.toLocaleString('zh-CN') + ' 条'));
        [['首页', 0], ['上一页', Math.max(0, offset - limit)], ['下一页', offset + limit], ['末页', (pages - 1) * limit]].forEach(function (item, i) {
          var button = h('button', { class: 'btn mini', type: 'button', disabled: i < 2 ? offset === 0 : page >= pages || item[1] > 20000 }, item[0]);
          button.addEventListener('click', function () { offset = item[1]; read(); }); footer.appendChild(button);
        });
        var more = h('button', { class: 'btn mini', type: 'button', hidden: shown >= data.rows.length }, '显示更多记录（' + Math.min(shown, data.rows.length) + ' / ' + data.rows.length + '）');
        more.addEventListener('click', function () { shown += 20; drawHistory(); });
        host.replaceChildren(h('div', { class: 'toolbar' }, h('label', { class: 'check' }, '显示指标', selector), h('button', { class: 'btn mini', type: 'button', onclick: function () { offset = 0; historyRevision = ''; read(); } }, '刷新第一页')),
          data.total ? h('div', { class: 'table-wrap' }, table) : h('div', { class: 'empty' }, '此账号还没有指标历史，可点卡片「抓取」开始。'), more, footer,
          h('div', { class: 'muted small' }, '先对完整历史排序再分页；增减与原始相邻采集比较，不随排序改变。'));
        if (data.total) options.columnTools(table, footer, columns, data.rows.map(function (record) { return record.display; }), weights);
      } read();
    }
    session.view = { current: current, draw: draw, poll: poll };
    Promise.resolve().then(function () {
      draw(); var task = session.task;
      if (task && task.phase === 'running') { task.sequence = (task.sequence || 0) + 1; task.polling = false; poll(task); }
    });
    return { isBusy: function () { return active() || !!dialog; }, validBinding: binding, sync: sync, text: text,
      makeButton: function (row) {
        var button = h('button', { class: 'btn mini', type: 'button', 'data-tracker-single': '', 'data-binding-valid': binding(row) ? '1' : '0', disabled: blocked() || !binding(row), title: binding(row) ? '仅抓取此账号并保存历史' : '请刷新账号列表核对绑定' }, '抓取');
        button.addEventListener('click', function () { start(row); }); return button;
      }, history: toggleHistory };
  };
}());
