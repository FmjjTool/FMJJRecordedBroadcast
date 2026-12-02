(function () {
  'use strict';
  window.renderInfoAccountCollection = function (root, ctx) {
    var h = ctx.h, api = ctx.api, post = ctx.post, s = ctx.state;
    if (!s.selected) s.selected = new Set();
    if (!s.weights) s.weights = [];
    var page = h('div', { class: 'account-collection' });
    root.replaceChildren(page);
    var notice = h('div', { class: 'small', role: 'status' });
    var body = h('div'), jobHost = h('div'), resultHost = h('div');
    page.append(notice, body, jobHost, resultHost);
    var current = function () { return page.isConnected && ctx.isCurrent(); };
    var view, inputs = [], pollTimer, mountedJob = '';
    function busy() { return !!(s.activity || s.saving); }
    function tell(text) { if (current()) notice.textContent = text; }
    function button(text, fn, cls) { return h('button', { type: 'button', class: 'btn ' + (cls || ''), onclick: fn }, text); }
    function field(label, control) { return h('label', { class: 'account-field' }, h('span', {}, label), control); }
    function integer(control, name, max) {
      if (!/^(0|[1-9][0-9]*)$/.test(control.value) || Number(control.value) > max) { control.focus(); throw new Error(name + '须为 0–' + max + ' 的整数'); }
      return Number(control.value);
    }
    function updateLocks() {
      if (!current() || !view) return;
      inputs.forEach(function (el) { el.disabled = busy(); });
      view.start.disabled = busy() || !targets().length;
      view.parse.disabled = busy();
      view.save.disabled = busy() || !!s.saveUnknown;
      view.reread.disabled = busy();
      view.group.parentElement.hidden = s.scope !== 'group';
      view.selected.textContent = '已选 ' + s.selected.size + ' 个；当前范围 ' + targets().length + ' 个';
      view.activity.replaceChildren();
      if (s.saving) view.activity.appendChild(h('span', {}, '保存中…'));
      var a = s.activity;
      if (a && a.unknown) view.activity.appendChild(h('span', {}, '任务提交结果未核实，已停止重复提交。请先核对服务端运行记录，确认本次任务状态。'));
      else if (a && !a.job) view.activity.appendChild(h('span', {}, '正在提交任务…'));
      if (s.saveUnknown) view.activity.appendChild(h('span', {}, '保存结果未核实；请重新读取后核对，页面不会自动重放。'));
    }
    function targets() {
      if (!view) return [];
      return view.accounts.filter(function (row) {
        return s.scope === 'selected' ? s.selected.has(row.url) : s.scope === 'group' ? (row.group_ids || []).indexOf(s.group || '') >= 0 : true;
      });
    }
    function renderResult(job) {
      if (!current()) return;
      var r = job.result || {};
      resultHost.replaceChildren(h('div', { class: 'card small' },
        r.summary || (job.status === 'error' ? (job.error || '采集失败，请核对任务记录后重试。') : job.status === 'cancelled' ? '已取消；已入库部分保留。' : '已完成；结果请在采集结果查看。'),
        r.limited ? h('p', {}, '达到本次安全预算，结果不完整。重新采集会从平台既有入口开始，不能保证推进到更旧历史。') : null,
        r.requested_count === 0 ? h('p', {}, '0 只取消用户条数限制；本批完成不代表平台历史已全部返回。') : null,
        r.counts ? h('p', {}, '新增账号 ' + r.counts.accounts + '，重复账号 ' + r.counts.duplicate_accounts + '，作品 ' + r.counts.posts + ' 条（新入库 ' + r.counts.new_posts + '），失败 ' + r.counts.failed) : null));
    }
    function attachJob() {
      var a = s.activity;
      if (!current() || !a || !a.job || mountedJob === a.job) return;
      mountedJob = a.job;
      var controls = h('div', { class: 'toolbar' }), status = h('span', { class: 'small', role: 'status' }), stateBusy = false, commandBusy = false;
      var toggle = button('暂停', function () {
        if (commandBusy) return; commandBusy = true; toggle.disabled = true;
        post('/api/info-accounts/collect/control', { job: a.job, action: a.paused ? 'resume' : 'pause' }).then(function (data) {
          applyState(data);
        }).catch(function () { if (current()) status.textContent = '控制结果未核实，请刷新状态后再操作。'; }).finally(function () { commandBusy = false; if (current()) pollState(); });
      });
      function applyState(data) {
        if (!current() || s.activity !== a) return;
        a.paused = !!data.pause_requested;
        toggle.textContent = a.paused ? '继续' : '暂停';
        toggle.disabled = commandBusy || !!data.finished || data.state === 'stopping';
        var labels = { running: '进行中', pause_requested: '正在暂停，等待在途请求返回', paused: '已暂停', stopping: '正在停止', finished: '已结束' };
        status.textContent = labels[data.state] || '状态待核对';
      }
      function pollState() {
        if (!current() || s.activity !== a || a.kind !== 'collect' || stateBusy) return;
        clearTimeout(pollTimer); stateBusy = true;
        api('/api/info-accounts/collect/state?job=' + encodeURIComponent(a.job)).then(applyState).catch(function () {
          if (current()) { status.textContent = '采集控制状态读取失败，请重试。'; toggle.disabled = true; }
        }).finally(function () { stateBusy = false; if (current() && s.activity === a) pollTimer = setTimeout(pollState, 1200); });
      }
      if (a.kind === 'collect') { controls.append(toggle, button('刷新状态', pollState), status); page.appendChild(controls); pollState(); }
      ctx.watchJob(jobHost, a.job, null, { cancelable: true, indeterminate: true, preserveCancelledProgress: true, preserveErrorProgress: true, clearPollErrorOnSuccess: true,
        onPollError: function (error, retry) {
          if (!current()) { if (typeof s.refresh === 'function') s.refresh(); return; }
          tell('任务仍保持锁定；状态读取失败，可重试读取。');
          view.activity.replaceChildren(button('重试读取任务', function () { if (current()) retry(); }));
        },
        onSettled: function (job) {
          if (s.activity !== a) return;
          s.lastJob = job; s.activity = null; clearTimeout(pollTimer);
          if (!current()) return;
          controls.remove(); renderResult(job); updateLocks();
          if (a.kind === 'parse' && job.status === 'done') load();
        }
      });
    }
    function submit(kind, payload) {
      if (busy()) return;
      var a = { kind: kind }; s.activity = a; updateLocks();
      post('/api/info-accounts/' + (kind === 'parse' ? 'parse' : 'collect'), payload).then(function (data) {
        if (!data || typeof data.job !== 'string' || !data.job) throw new Error('missing task');
        a.job = data.job;
        if (current()) { updateLocks(); attachJob(); }
        else if (typeof s.refresh === 'function') s.refresh();
      }).catch(function () {
        a.unknown = true;
        if (current()) updateLocks();
        else if (typeof s.refresh === 'function') s.refresh();
      });
    }
    function render(data) {
      if (!current()) return;
      var settings = data.settings || {}, cap = data.capabilities || {};
      var accounts = (data.accounts || []).filter(function (row) { return row.url; });
      var available = new Set(accounts.map(function (r) { return r.url; }));
      s.selected.forEach(function (url) { if (!available.has(url)) s.selected.delete(url); });
      if (!s.form) s.form = { count: settings.count == null ? 10 : settings.count, incremental: !!settings.incremental, date_start: settings.date_start || '', date_end: settings.date_end || '', rate_count: settings.rate_count == null ? 10 : settings.rate_count, rate_interval: settings.rate_interval == null ? 10 : settings.rate_interval };
      var f = s.form; inputs = [];
      function input(key, type, options) {
        var el = h('input', Object.assign({ class: 'input', type: type || 'number', value: String(f[key]), 'aria-label': options.label }, options || {}));
        el.addEventListener('input', function () { f[key] = el.value; }); inputs.push(el); return el;
      }
      var count = input('count', 'number', { label: '每账号条数', min: '0', max: '100000', step: '1' });
      var rateCount = input('rate_count', 'number', { label: '限流条数', min: '0', max: '100000', step: '1' });
      var interval = input('rate_interval', 'number', { label: '冷却秒数', min: '0', max: '3600', step: 'any' });
      var startDate = input('date_start', 'date', { label: '开始日期' }), endDate = input('date_end', 'date', { label: '结束日期' });
      var incremental = h('input', { type: 'checkbox', checked: !!f.incremental, 'aria-label': '增量模式' });
      incremental.addEventListener('change', function () { f.incremental = incremental.checked; }); inputs.push(incremental);
      var scope = h('select', { class: 'select', 'aria-label': '采集范围' }, h('option', { value: 'all' }, '全部账号'), h('option', { value: 'selected' }, '选中账号'), h('option', { value: 'group' }, '指定分组'));
      scope.value = s.scope || 'all'; s.scope = scope.value; inputs.push(scope);
      var group = h('select', { class: 'select', 'aria-label': '采集分组' }, h('option', { value: '' }, '请选择分组'));
      (data.groups || []).forEach(function (r) { group.appendChild(h('option', { value: r.id }, r.name)); }); group.value = s.group || ''; inputs.push(group);
      scope.onchange = function () { s.scope = scope.value; updateLocks(); }; group.onchange = function () { s.group = group.value; updateLocks(); };
      var platform = h('select', { class: 'select', 'aria-label': '筛选平台' }, h('option', { value: '' }, '全部平台'));
      (data.by_platform || []).forEach(function (r) { platform.appendChild(h('option', { value: r.key }, r.name + '（' + r.count + '）')); }); platform.value = s.platform || '';
      var tableHost = h('div'), selected = h('span', { class: 'small muted' });
      function rows() { return accounts.filter(function (r) { return !s.platform || r.platform === s.platform; }); }
      function draw() {
        var columns = [{key:'selected',label:'选择'},{key:'platform_name',label:'平台'},{key:'name',label:'账号'},{key:'url',label:'链接'},{key:'groups',label:'分组'},{key:'note',label:'备注'},{key:'kind',label:'类型'}];
        var head = h('tr'), tbody = h('tbody'), shown = ctx.sortRows(rows(), columns, s);
        columns.forEach(function (c) { var th = h('th', { scope: 'col' });
          if (c.key === 'selected') th.textContent = c.label; else th.appendChild(button(c.label + (s.order === c.key ? (s.asc ? ' ↑' : ' ↓') : ''), function () { ctx.cycleSort(s, c.key); draw(); })); head.appendChild(th); });
        shown.forEach(function (r) { var tr = h('tr'); columns.forEach(function (c) {
          var value = r[c.key] == null ? '' : String(r[c.key]), td = h('td', { 'data-label': c.label, title: value });
          if (c.key === 'selected') { var check = h('input', { type: 'checkbox', checked: s.selected.has(r.url), 'aria-label': '选择 ' + (r.name || r.url) });
            check.onchange = function () { if (check.checked) s.selected.add(r.url); else s.selected.delete(r.url); updateLocks(); }; td.appendChild(check);
          } else if (c.key === 'url') { try { var u = new URL(value); if (u.protocol === 'https:' || u.protocol === 'http:') td.appendChild(h('a', { href: value, target: '_blank', rel: 'noopener noreferrer' }, value)); else td.textContent = value; } catch (_) { td.textContent = value; } }
          else td.textContent = c.key === 'kind' ? ({auto:'自动',video:'只视频',dynamic:'只动态',all:'全部'}[value] || value || '—') : value || '—'; tr.appendChild(td); }); tbody.appendChild(tr); });
        var footer = h('div', { class: 'toolbar' }), table = h('table', { class: 'db-table account-table' }, h('thead', {}, head), tbody);
        if (shown.length) { tableHost.replaceChildren(h('div', { class: 'table-wrap' }, table), footer); ctx.columnTools(table, footer, columns, shown, s.weights); }
        else tableHost.replaceChildren(h('p', {}, accounts.length ? '当前平台没有账号。' : '暂无账号；可批量添加账号主页链接。'));
      }
      platform.onchange = function () { s.platform = platform.value; draw(); };
      var parseText = h('textarea', { class: 'textarea', rows: '3', 'aria-label': '账号或作品链接', placeholder: '一行一个链接或分享文案，最多 200 行' }); parseText.value = s.parseText || '';
      parseText.oninput = function () { s.parseText = parseText.value; }; inputs.push(parseText);
      var parse = button('开始解析', function () { if (!parseText.value.trim()) return tell('请先输入账号主页或作品链接。'); submit('parse', { text: parseText.value }); }, 'primary');
      var start = button('开始采集', function () {
        try {
          var n = Number(interval.value);
          if (interval.value.trim() === '' || !Number.isFinite(n) || n < 0 || n > 3600) { interval.focus(); throw new Error('冷却秒数须为 0–3600 的有限数值'); }
          if (startDate.value && endDate.value && startDate.value > endDate.value) throw new Error('开始日期不能晚于结束日期');
          if (s.scope === 'group' && !group.value) throw new Error('请先选择分组');
          submit('collect', { scope: s.scope, group_id: s.scope === 'group' ? group.value : '', urls: s.scope === 'selected' ? Array.from(s.selected) : [], count: integer(count, '每账号条数', 100000), rate_count: integer(rateCount, '限流条数', 100000), rate_interval: n, incremental: incremental.checked, auto_download: false, date_start: startDate.value, date_end: endDate.value });
        } catch (e) { tell(e.message); }
      }, 'primary');
      var save = button('保存增量与日期设置', function () {
        if (busy() || s.saveUnknown) return;
        if (startDate.value && endDate.value && startDate.value > endDate.value) return tell('开始日期不能晚于结束日期');
        s.saving = true; updateLocks();
        post('/api/info-accounts/settings', { incremental: incremental.checked, auto_download: false, date_start: startDate.value, date_end: endDate.value }).then(function () { s.saved = true; if (current()) tell('增量与日期设置已保存并核对。'); }).catch(function () { s.saveUnknown = true; if (current()) tell('设置保存结果未核实，请重新读取核对。'); }).finally(function () { s.saving = false; if (current()) updateLocks(); else if (typeof s.refresh === 'function') s.refresh(); });
      });
      var reread = button('重新读取设置', function () { load(true); });
      view = { accounts: accounts, start: start, parse: parse, save: save, reread: reread, group: group, selected: selected, activity: h('div', { class: 'toolbar account-activity' }) };
      body.replaceChildren(
        h('section', { class: 'card' }, h('div', { class: 'row-title' }, '批量添加 / 解析'), parseText, h('div', { class: 'toolbar' }, parse)),
        h('section', { class: 'card' }, h('div', { class: 'toolbar' }, h('span', { class: 'row-title' }, '账号列表'), platform, button('全选当前平台', function () { rows().forEach(function (r) { s.selected.add(r.url); }); draw(); updateLocks(); }), button('取消当前平台选择', function () { rows().forEach(function (r) { s.selected.delete(r.url); }); draw(); updateLocks(); }), selected), tableHost),
        h('section', { class: 'card' }, h('div', { class: 'row-title' }, '采集设置'),
          h('div', { class: 'account-fields' }, field('采集范围', scope), field('采集分组', group), field('每账号条数', count), field('限流条数', rateCount), field('冷却秒数', interval), field('开始日期', startDate), field('结束日期', endDate), field('增量模式', incremental)),
          h('p', { class: 'small muted' }, cap.unlimited_note || '0 不限用户条数，仍受平台能力和本次安全预算约束。'),
          h('p', { class: 'small muted' }, '限流条数或冷却秒数为 0 时关闭主动冷却；同平台账号共享限流。条数和限流参数仅用于本次任务。'),
          h('p', { class: 'small muted' }, cap.pause_note || '暂停在下一检查点生效，在途请求返回前显示正在暂停。'),
          h('p', { class: 'small' }, cap.auto_download_reason || '自动下载暂不可用，采集入库仍可使用。'),
          h('div', { class: 'toolbar' }, save, reread)),
        h('section', { class: 'card' }, h('div', { class: 'toolbar' }, start), view.activity));
      draw(); updateLocks(); if (s.lastJob) renderResult(s.lastJob); attachJob();
    }
    function load(reread) {
      tell('正在读取账号清单…');
      api('/api/info-accounts').then(function (data) {
        if (!current()) return; if (reread) { s.form = null; s.saveUnknown = false; } render(data); tell('');
      }).catch(function () { if (!current()) return; notice.replaceChildren(h('span', {}, '账号清单读取失败，请重试。'), button('重试读取', function () { load(reread); })); });
    }
    s.refresh = function () { if (current()) { updateLocks(); attachJob(); if (!s.activity && s.lastJob) renderResult(s.lastJob); } };
    load();
  };
}());
