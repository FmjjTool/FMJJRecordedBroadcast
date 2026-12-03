(function () {
  'use strict';
  var session = null, KEY = 'webui-wiki-analytics-v1', JOB = /^[0-9a-f]{12}$/;
  function object(value) { return !!value && typeof value === 'object' && !Array.isArray(value); }
  function plain(value) { return typeof value === 'string' ? value.slice(0, 2000) : ''; }
  window.mountWikiAnalytics = function (host, options) {
    var h = options.h, sequence = 0, currentData = null, selected = '', shown = 20;
    var sort = { order: '', asc: true }, timer = null, weights = [];
    var scope = h('select', { class: 'select', 'aria-label': '统计口径', 'data-analytics-scope': '' });
    var day = h('input', { class: 'input', type: 'date', 'aria-label': '采集日期', 'data-analytics-date': '' });
    var history = h('div'), metrics = h('div'), logs = h('div'), resultHost = h('div', { 'aria-live': 'polite' });
    var readError = h('div', { class: 'error', role: 'status', hidden: true });
    var refresh = h('button', { class: 'btn', type: 'button' }, '刷新历史');
    var today = h('button', { class: 'btn', type: 'button' }, '采集今日');
    var chosen = h('button', { class: 'btn', type: 'button' }, '补采此日');
    var recent = h('button', { class: 'btn primary', type: 'button' }, '补采近7天');
    var columns = [{ key: 'stat_date', label: '日期' }, { key: 'visitors', label: '访客' },
      { key: 'sessions', label: '打开' }, { key: 'pageviews', label: '浏览量' }];
    function active() { return session && session.phase !== 'settled'; }
    function current() { return options.current() && host.isConnected; }
    function readMessage(value) { readError.textContent = value; readError.hidden = !value; }
    function save() {
      try { sessionStorage.setItem(KEY, JSON.stringify({ job: session.job || '', scope: session.scope, mode: session.mode, days: session.days })); return true; }
      catch (_error) { return false; }
    }
    function sync() {
      [today, chosen, recent].forEach(function (button) { button.disabled = active() || !currentData; });
      scope.disabled = !!active(); day.disabled = !!active();
    }
    function clearMarker() { try { sessionStorage.removeItem(KEY); } catch (_error) {} }
    function values(rows, focusKey) {
      var records = options.sortRows(rows, columns, sort), body = h('tbody'), head = h('tr'), focusButton;
      columns.forEach(function (column) {
        var button = h('button', { class: 'btn ghost mini', type: 'button',
          style: 'max-width:100%;padding:3px 0;white-space:normal' }, column.label
          + (sort.order === column.key ? sort.asc ? ' ↑' : ' ↓' : ''));
        button.addEventListener('click', function () { options.cycleSort(sort, column.key); shown = 20; drawHistory(column.key); });
        if (column.key === focusKey) focusButton = button;
        head.appendChild(h('th', { 'aria-sort': sort.order === column.key ? sort.asc ? 'ascending' : 'descending' : 'none' }, button));
      });
      records.slice(0, shown).forEach(function (row) {
        var tr = h('tr'); columns.forEach(function (column) {
          var text = row[column.key] == null ? '—' : String(row[column.key]);
          tr.appendChild(h('td', { title: text, style: column.key === 'stat_date'
            ? 'white-space:normal;overflow-wrap:anywhere' : '' }, text));
        }); body.appendChild(tr);
      });
      var table = h('table', { class: 'db-table', 'aria-label': '站点访问统计历史',
        style: 'min-width:0;table-layout:fixed' }, h('thead', {}, head), body);
      var footer = h('div', { class: 'toolbar small', style: 'margin-top:8px;flex-wrap:wrap' },
        '第 1 / 1 页 · 共 ' + rows.length + ' 条');
      var more = h('button', { class: 'btn mini', type: 'button', hidden: shown >= rows.length }, '显示更多');
      more.addEventListener('click', function () { shown += 20; drawHistory(); }); footer.appendChild(more);
      history.replaceChildren(h('div', { class: 'table-wrap' }, table), footer);
      options.columnTools(table, footer, columns, rows, weights);
      if (focusButton) focusButton.focus();
    }
    function drawHistory(focusKey) {
      if (!currentData) return;
      var rows = currentData.history;
      if (rows.length) values(rows, focusKey);
      else history.replaceChildren(h('div', { class: 'empty' }, '此口径还没有统计，选择日期并采集后在此查看。'));
    }
    function drawMetrics() {
      metrics.replaceChildren(h('div', { class: 'small', style: 'margin:8px 0' },
        plain(currentData.scope_label) + ' · ' + (currentData.has_today ? '今日已采集' : '今日未采集')));
      var latest = currentData.history[0];
      if (!latest) return;
      var grid = h('div', { class: 'metric-grid', style: 'margin-bottom:8px' });
      [['最近日期', 'stat_date'], ['访客', 'visitors'], ['打开', 'sessions'],
        ['浏览量', 'pageviews'], ['在线', 'online']].forEach(function (item) {
        grid.appendChild(h('div', { class: 'metric' }, h('div', { class: 'label' }, item[0]),
          h('div', { class: 'value' }, String(latest[item[1]]))));
      }); metrics.appendChild(grid);
    }
    function drawLogs() {
      logs.replaceChildren();
      var rows = currentData.fetch_log.slice(0, 5);
      if (!rows.length) return;
      logs.appendChild(h('div', { class: 'row-title', style: 'margin:12px 0 6px' }, '采集日志'));
      var list = h('div', { role: 'list' });
      rows.forEach(function (row) {
        list.appendChild(h('div', { class: 'small', role: 'listitem', 'data-analytics-log': '',
          style: 'margin:6px 0;overflow-wrap:anywhere' },
          plain(row.at) + ' · ' + (row.ok ? '成功' : '失败') + ' · ' + plain(row.message)));
      }); logs.appendChild(list);
    }
    function validOverview(data, expected) {
      return object(data) && ['human', 'qualified', 'all'].indexOf(data.scope) >= 0
        && (!expected || expected === data.scope) && Array.isArray(data.history) && data.history.length <= 90
        && Array.isArray(data.scope_options) && data.scope_options.length === 3
        && Array.isArray(data.fetch_log) && data.fetch_log.length <= 50
        && data.fetch_log.every(function (row) { return object(row) && typeof row.at === 'string'
          && typeof row.message === 'string' && (row.ok === 0 || row.ok === 1); })
        && typeof data.today === 'string' && typeof data.min_date === 'string'
        && data.history.every(function (row) { return object(row) && row.scope === data.scope
          && typeof row.stat_date === 'string' && ['visitors', 'sessions', 'pageviews', 'online'].every(function (key) {
            return Number.isSafeInteger(row[key]) && row[key] >= 0;
          }); });
    }
    function read() {
      var mine = ++sequence, expected = selected;
      currentData = null; sync();
      refresh.disabled = true; readMessage('');
      options.api('/api/localwiki/analytics' + (expected ? '?scope=' + encodeURIComponent(expected) : '')).then(function (data) {
        if (!current() || mine !== sequence) return;
        if (!validOverview(data, expected)) throw Error('统计历史与所选口径不匹配，请刷新后核对');
        currentData = data; selected = data.scope;
        scope.replaceChildren(); data.scope_options.forEach(function (option) {
          scope.appendChild(h('option', { value: option.value }, option.label));
        }); scope.value = selected; day.min = data.min_date; day.max = data.today;
        if (!day.value) day.value = data.today;
        drawMetrics(); drawLogs(); shown = 20; drawHistory(); sync();
      }).catch(function (error) {
        if (!current() || mine !== sequence) return;
        currentData = null; history.replaceChildren(); metrics.replaceChildren(); logs.replaceChildren();
        readMessage('读取统计失败：' + plain(error.message)); sync();
      }).then(function () { if (current() && mine === sequence) refresh.disabled = false; });
    }
    function drawTask() {
      if (!current()) return;
      resultHost.replaceChildren(); sync();
      if (!session) return;
      if (session.phase === 'settled') {
        var result = session.result;
        var ok = object(result) && result.version === 1 && result.scope === session.scope
          && result.mode === session.mode && Number.isInteger(result.requested)
          && result.requested >= 1 && result.requested <= 7 && Array.isArray(result.results)
          && result.results.length === result.requested && result.requested === session.days.length
          && result.results.every(function (row, index) { return object(row) && row.date === session.days[index] && row.scope === session.scope; });
        var rows = ok ? result.results : [];
        var verified = ok ? rows.filter(function (row) { return object(row) && row.scope === result.scope && row.status === 'saved' && row.verified === true; }).length : 0;
        var complete = ok && session.status === 'done' && verified === result.requested && result.status === 'verified';
        resultHost.appendChild(h('div', { class: 'row-title' }, complete ? '统计采集已完成' : '统计采集未完整完成，请核对明细'));
        resultHost.appendChild(h('div', { class: 'small' }, ok ? '已核对保存 ' + verified + '/' + result.requested + ' 天；已完成数据保留。' : '任务回执无法核实，请刷新同口径历史核对；不会自动重发请求。'));
        var labels = { saved: '已保存并核对', failed: '失败', needs_review: '待核对', not_started: '未开始', cancelled: '已取消' };
        rows.forEach(function (row) {
          resultHost.appendChild(h('div', { class: 'small', style: 'overflow-wrap:anywhere' },
            plain(row.date) + ' · ' + (labels[row.status] || '待核对') + (row.message ? ' · ' + plain(row.message) : '')));
        }); return;
      }
      resultHost.appendChild(h('div', { class: 'small' }, session.phase === 'unknown'
        ? '采集提交结果不确定，可能已经开始；请在任务页核对，页面已锁定重复提交。'
        : session.pollError || '统计采集进行中；已完成日期逐项保存，取消保留已完成数据。'));
      if (session.phase === 'unknown') return;
      resultHost.appendChild(h('div', { class: 'progress is-indeterminate', role: 'progressbar', 'aria-label': '统计采集进度' }, h('i', { style: 'width:35%' })));
      if (session.phase === 'running') {
        var cancel = h('button', { class: 'btn mini', type: 'button', disabled: !!session.cancelRequested }, session.cancelRequested ? '取消中…' : '取消采集');
        cancel.addEventListener('click', function () {
          if (session.cancelRequested) return;
          session.cancelRequested = true; drawTask(); var task = session;
          options.post('/api/jobs/' + task.job + '/cancel', {}).then(function () { poll(task); }).catch(function () {
            if (session !== task) return;
            task.pollError = '取消结果未确认，请重新读取任务状态。'; drawTask();
          });
        });
        resultHost.appendChild(h('div', { class: 'toolbar', style: 'margin:8px 0' }, cancel,
          h('button', { class: 'btn mini', type: 'button', onclick: function () { poll(session); } }, '重新读取任务')));
      }
    }
    function poll(task) {
      if (!current() || session !== task || task.phase !== 'running' || task.polling) return;
      clearTimeout(timer); task.polling = true;
      options.api('/api/jobs/' + task.job).then(function (job) {
        if (session !== task) return;
        task.polling = false;
        if (!object(job) || job.id !== task.job || job.kind !== 'wiki_collect'
          || ['pending','queued','running','stopping','done','error','cancelled'].indexOf(job.status) < 0) throw Error();
        task.pollError = '';
        if (['done','error','cancelled'].indexOf(job.status) >= 0) {
          task.phase = 'settled'; task.status = job.status; task.result = job.result; clearMarker();
          if (current()) read();
        }
        if (!current()) return; drawTask();
        if (task.phase === 'running') timer = setTimeout(function () { poll(task); }, 700);
      }).catch(function () {
        if (session !== task) return;
        task.polling = false; task.pollError = '读取任务失败，任务可能仍在进行；请重新读取，页面不会重发采集。'; drawTask();
      });
    }
    function submit(mode) {
      if (active() || !currentData || !current()) return;
      var payload = { scope: selected, mode: mode, confirmed: true };
      if (mode === 'date') {
        if (!day.value || day.value < currentData.min_date || day.value > currentData.today) {
          readMessage('请选择今天或近90天内的日期。'); day.focus(); return;
        } payload.date = day.value;
      }
      var range = mode === 'date' ? payload.date : mode === 'today' ? currentData.today : '昨天起向前7天（不含今天）';
      if (!window.confirm('采集「' + plain(currentData.scope_label) + '」的' + range + '？同日同口径记录将更新；其它口径保留。')) return;
      var days = [mode === 'date' ? payload.date : currentData.today];
      if (mode === 'recent7') {
        days = []; var base = Date.parse(currentData.today + 'T00:00:00Z');
        for (var index = 1; index <= 7; index++) days.push(new Date(base - index * 86400000).toISOString().slice(0, 10));
      }
      session = { phase: 'submitting', job: '', scope: selected, mode: mode, days: days };
      if (!save()) { session = null; readMessage('无法保留本次任务状态，尚未提交，请允许会话存储后重试。'); return; }
      drawTask(); var task = session;
      options.post('/api/tools/localwiki/collect', payload).then(function (result) {
        if (session !== task) return;
        if (!object(result) || Object.keys(result).length !== 1 || typeof result.job !== 'string' || !JOB.test(result.job)) throw Error();
        task.job = result.job; task.phase = 'running'; save(); drawTask(); poll(task);
      }).catch(function () { if (session !== task) return; task.phase = 'unknown'; drawTask(); });
    }
    if (!session) {
      try {
        var raw = sessionStorage.getItem(KEY);
        if (raw !== null) {
          var value = JSON.parse(raw);
          var bound = object(value)
            && ['human','qualified','all'].indexOf(value.scope) >= 0 && ['today','date','recent7'].indexOf(value.mode) >= 0
            && Array.isArray(value.days) && value.days.length === (value.mode === 'recent7' ? 7 : 1)
            && value.days.every(function (item) { return typeof item === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(item); });
          var known = bound && typeof value.job === 'string' && JOB.test(value.job);
          session = { phase: known ? 'running' : 'unknown', job: known ? value.job : '',
            scope: bound ? value.scope : '', mode: bound ? value.mode : '', days: bound ? value.days : [] };
        }
      } catch (_error) { session = { phase: 'unknown', job: '' }; }
    }
    if (session && ['human','qualified','all'].indexOf(session.scope) >= 0) selected = session.scope;
    scope.addEventListener('change', function () { if (active()) return; selected = scope.value; read(); });
    refresh.addEventListener('click', read); today.addEventListener('click', function () { submit('today'); });
    chosen.addEventListener('click', function () { submit('date'); }); recent.addEventListener('click', function () { submit('recent7'); });
    var style = 'display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:8px 0';
    host.replaceChildren(h('div', { class: 'card', style: 'margin-bottom:12px;min-width:0' },
      h('div', { class: 'row-title' }, '站点访问统计'),
      h('div', { style: style }, h('label', {}, '统计口径 ', scope), refresh), metrics,
      h('div', { style: style }, h('label', {}, '采集日期 ', day), chosen, today, recent),
      readError, resultHost, history, logs));
    drawTask(); read(); if (session && session.phase === 'running') { session.polling = false; poll(session); }
  };
}());
