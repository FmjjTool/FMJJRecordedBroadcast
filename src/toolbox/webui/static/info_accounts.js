(function () {
  'use strict';
  var platformPriority = ['douyin', 'bilibili', 'weibo'];
  function platformRank(key) {
    if (!key) return platformPriority.length + 1;
    var rank = platformPriority.indexOf(key);
    return rank >= 0 ? rank : platformPriority.length;
  }
  function defaultAccountOrder(a, b) {
    if (a.platform === b.platform) return 0;
    var rank = platformRank(a.platform) - platformRank(b.platform);
    if (rank) return rank;
    var left = (a.platform_name || a.platform).toLowerCase();
    var right = (b.platform_name || b.platform).toLowerCase();
    return left < right ? -1 : left > right ? 1 : 0;
  }

  window.renderInfoAccountCollection = function (root, ctx) {
    var h = ctx.h, api = ctx.api, post = ctx.post, s = ctx.state;
    if (!s.selected) s.selected = new Set();
    if (!s.weights) s.weights = [];
    var autoMarker = 'webui-info-auto-collection-v1';
    function rememberActivity(activity) {
      if (!activity.persistent) return true;
      try { sessionStorage.setItem(autoMarker, JSON.stringify({ job: activity.job || '', phase: activity.unknown ? 'unknown' : activity.job ? 'running' : 'submitting' })); return true; }
      catch (ignored) { return false; }
    }
    function forgetActivity(activity) {
      if (activity.persistent) { try { sessionStorage.removeItem(autoMarker); } catch (ignored) {} }
    }
    if (!s.activity) {
      var markerRaw;
      try {
        markerRaw = sessionStorage.getItem(autoMarker);
        if (markerRaw !== null) {
          var marker = JSON.parse(markerRaw), known = marker && marker.phase === 'running' && typeof marker.job === 'string' && /^[0-9a-f]{12}$/.test(marker.job);
          s.activity = { kind: 'collect', persistent: true, job: known ? marker.job : '', unknown: !known };
        }
      } catch (ignored) { s.activity = { kind: 'collect', persistent: true, unknown: true }; }
    }
    var page = h('div', { class: 'account-collection' });
    root.replaceChildren(page);
    var notice = h('div', { class: 'small', role: 'status' });
    var body = h('div'), jobHost = h('div'), resultHost = h('div');
    page.append(notice, body, jobHost, resultHost);
    var current = function () { return page.isConnected && ctx.isCurrent(); };
    body.addEventListener('wheel', function () {
      var control = document.activeElement;
      if (control && body.contains(control) && (control.tagName === 'SELECT' || control.type === 'number')) control.blur();
    }, { capture: true, passive: true });
    var view, inputs = [], pollTimer, mountedJob = '';
    function busy() { return !!(s.activity || s.saving || s.confirming); }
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
      view.auto.disabled = busy() || !view.autoAvailable;
      view.quality.disabled = view.threads.disabled = busy() || !view.autoAvailable || !view.auto.checked;
      view.start.disabled = busy() || !targets().length;
      view.parse.disabled = busy();
      view.save.disabled = busy() || !!s.saveUnknown;
      view.reread.disabled = busy();
      view.group.parentElement.hidden = s.scope !== 'group';
      view.selected.textContent = '已选 ' + s.selected.size + ' 个；当前范围 ' + targets().length + ' 个';
      view.activity.replaceChildren();
      if (s.saving) view.activity.appendChild(h('span', {}, '保存中…'));
      if (s.confirming) view.activity.appendChild(h('span', {}, '请核对自动下载范围。'));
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
      var r = job.result || {}, c = r.collection, d = r.auto_download;
      var card = h('div', { class: 'card small', 'data-collection-receipt': '', style: 'overflow-wrap:anywhere' },
        r.summary || (job.status === 'error' ? (job.error || '采集失败，请核对任务记录后重试。') : job.status === 'cancelled' ? '已取消；已入库部分保留。' : '任务已结束；请核对采集结果。'),
        c ? h('p', {}, (c.complete === true ? '本批采集入库已完成并核对' : '本批采集未完整完成，已入库部分保留') + '；共 ' + String(c.items == null ? 0 : c.items) + ' 条。') : null,
        r.limited ? h('p', {}, '达到本次安全预算，结果不完整。重新采集会从平台既有入口开始，不能保证推进到更旧历史。') : null,
        r.requested_count === 0 ? h('p', {}, '0 只取消用户条数限制；本批完成不代表平台历史已全部返回。') : null,
        r.counts ? h('p', {}, '新增账号 ' + r.counts.accounts + '，重复账号 ' + r.counts.duplicate_accounts + '，作品 ' + r.counts.posts + ' 条（新入库 ' + r.counts.new_posts + '），失败 ' + r.counts.failed) : null);
      resultHost.replaceChildren(card);
      if (!d || d.enabled !== true) return;
      var download = h('section', { class: 'card small', 'data-auto-download-receipt': '', style: 'overflow-wrap:anywhere' });
      download.appendChild(h('div', { class: 'row-title' }, d.complete === true ? '自动下载已完成' : d.cancelled === true ? '自动下载已取消，已完成文件保留' : '自动下载未完整完成，请核对逐项回执'));
      download.appendChild(h('p', {}, d.summary || d.reason || '下载回执未完整返回，请核对服务端文件；页面不会自动重试。'));
      if (d.reason) download.appendChild(h('p', {}, String(d.reason)));
      download.appendChild(h('p', {}, '采集入库和下载分别核对；下载失败不会撤销已入库内容，也不代表账号历史完整。'));
      var files = Array.isArray(d.files) ? d.files : [], at = 0, list = h('ul', { style: 'padding-left:20px' });
      var labels = { downloaded: '已下载', skipped: '已跳过', failed: '失败', unsupported: '不支持', cancelled: '已取消', unstarted: '未开始', published_unverified: '已发布待核对', unknown: '回执待核对' };
      var more = button('显示更多回执', function () { drawFiles(); });
      function drawFiles() {
        var end = Math.min(at + 20, files.length);
        for (; at < end; at++) {
          var file = files[at];
          if (!file || typeof file !== 'object') continue;
          list.appendChild(h('li', { style: 'margin-top:4px;overflow-wrap:anywhere' }, (labels[file.status] || '待核对') + ' · '
            + String(file.name || ('条目 ' + (Number.isInteger(file.record) && file.record >= 0 ? file.record + 1 : at + 1)))
            + (file.message ? ' · ' + String(file.message) : '')));
        }
        more.hidden = at >= files.length;
        more.textContent = '显示更多回执（已显示 ' + at + ' / ' + files.length + '）';
      }
      download.append(list, more); drawFiles();
      if (Number.isInteger(d.files_omitted) && d.files_omitted > 0) download.appendChild(h('p', {}, '另有 ' + d.files_omitted + ' 项超过本次回执展示预算，请在服务端核对文件。'));
      resultHost.appendChild(download);
    }
    function confirmAuto(payload, accountCount) {
      if (busy() || !current()) return;
      s.confirming = true; updateLocks();
      var previous = document.activeElement, finished = false;
      var dialog = h('dialog', { class: 'preview-overlay', 'aria-label': '确认采集并下载', 'aria-modal': 'true',
        style: 'width:100%;height:100%;max-width:none;max-height:none;margin:0;border:0;box-sizing:border-box;color:var(--text)' });
      var cancel = button('取消', function () { finish(false); });
      var accept = button('开始采集并下载', function () { finish(true); }, 'primary');
      var box = h('div', { class: 'preview-box', style: 'width:600px;max-width:100%;min-width:0' },
        h('div', { style: 'padding:12px;overflow:auto;overflow-wrap:anywhere' },
          h('div', { class: 'row-title' }, '确认采集并下载'),
          h('p', {}, '采集当前范围内 ' + accountCount + ' 个账号，本批入库并核对后自动下载已核实的作品。'),
          h('p', {}, '下载画质：' + payload.quality + '；并行文件数：' + payload.threads + '。'),
          h('p', {}, '媒体写入运行 WebUI 的电脑导出目录（video_data）；保留已有文件，不覆盖。下载失败不撤销入库结果；不支持的格式会逐项说明。'),
          h('p', {}, '采集与下载共用本次安全预算，不能断点续传；未核实的回执不会自动重试。')),
        h('div', { class: 'toolbar', style: 'justify-content:flex-end;padding:12px' }, cancel, accept));
      dialog.appendChild(box); page.appendChild(dialog);
      var observer = new MutationObserver(function () { if (!current()) finish(false); });
      observer.observe(document.documentElement, { childList: true, subtree: true });
      function finish(accepted) {
        if (finished) return; finished = true; observer.disconnect();
        var canSubmit = accepted && current();
        dialog.close(); dialog.remove(); s.confirming = false;
        if (current()) { updateLocks(); if (previous && previous.isConnected) previous.focus(); }
        else if (typeof s.refresh === 'function') s.refresh();
        if (canSubmit) submit('collect', payload);
      }
      dialog.addEventListener('cancel', function (event) { event.preventDefault(); finish(false); });
      dialog.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); finish(false); } });
      dialog.showModal(); cancel.focus();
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
          s.lastJob = job; s.activity = null; forgetActivity(a); clearTimeout(pollTimer);
          if (!current()) return;
          controls.remove(); renderResult(job); updateLocks();
          if (a.kind === 'parse' && job.status === 'done') load();
        }
      });
    }
    function submit(kind, payload) {
      if (busy()) return;
      var a = { kind: kind, persistent: kind === 'collect' && payload.auto_download === true };
      if (!rememberActivity(a)) return tell('任务未提交：无法保留自动下载任务状态，请允许会话存储后重试。');
      s.activity = a; updateLocks();
      post('/api/info-accounts/' + (kind === 'parse' ? 'parse' : 'collect'), payload).then(function (data) {
        if (!data || typeof data.job !== 'string' || !data.job) throw new Error('missing task');
        if (a.persistent && !/^[0-9a-f]{12}$/.test(data.job)) throw new Error('invalid task');
        a.job = data.job; rememberActivity(a);
        if (current()) { updateLocks(); attachJob(); }
        else if (typeof s.refresh === 'function') s.refresh();
      }).catch(function () {
        a.unknown = true; rememberActivity(a);
        if (current()) updateLocks();
        else if (typeof s.refresh === 'function') s.refresh();
      });
    }
    function render(data) {
      if (!current()) return;
      var settings = data.settings || {}, cap = data.capabilities || {};
      var autoAvailable = cap.auto_download === true && Array.isArray(cap.qualities) && cap.qualities.length > 0 && cap.qualities.length <= 12
        && cap.qualities.every(function (v) { return typeof v === 'string' && v.length > 0 && v.length <= 30; })
        && Array.isArray(cap.threads) && cap.threads.length > 0 && cap.threads.length <= 7
        && cap.threads.every(function (v) { return Number.isInteger(v) && [1, 2, 4, 8, 16, 32, 64].indexOf(v) >= 0; })
        && cap.qualities.indexOf(cap.default_quality) >= 0 && cap.threads.indexOf(cap.default_threads) >= 0;
      var accounts = (data.accounts || []).filter(function (row) { return row.url; });
      var available = new Set(accounts.map(function (r) { return r.url; }));
      s.selected.forEach(function (url) { if (!available.has(url)) s.selected.delete(url); });
      if (!s.form) s.form = { count: settings.count == null ? 10 : settings.count, incremental: !!settings.incremental, date_start: settings.date_start || '', date_end: settings.date_end || '', rate_count: settings.rate_count == null ? 10 : settings.rate_count, rate_interval: settings.rate_interval == null ? 10 : settings.rate_interval };
      var f = s.form; inputs = [];
      if (typeof f.auto_download !== 'boolean') f.auto_download = settings.auto_download === true;
      if (autoAvailable) {
        if (cap.qualities.indexOf(f.quality) < 0) f.quality = cap.default_quality;
        if (cap.threads.indexOf(f.threads) < 0) f.threads = cap.default_threads;
      }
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
      var automatic = h('input', { type: 'checkbox', checked: autoAvailable && f.auto_download, 'aria-label': '采集后自动下载' });
      automatic.addEventListener('change', function () { f.auto_download = automatic.checked; updateLocks(); }); inputs.push(automatic);
      var quality = h('select', { class: 'select', 'aria-label': '自动下载画质' });
      var threads = h('select', { class: 'select', 'aria-label': '自动下载线程' });
      if (autoAvailable) {
        cap.qualities.forEach(function (v) { quality.appendChild(h('option', { value: v }, v)); });
        cap.threads.forEach(function (v) { threads.appendChild(h('option', { value: String(v) }, String(v))); });
        quality.value = f.quality; threads.value = String(f.threads);
      }
      quality.addEventListener('change', function () { f.quality = quality.value; });
      threads.addEventListener('change', function () { f.threads = Number(threads.value); });
      inputs.push(quality, threads);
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
        var head = h('tr'), tbody = h('tbody'), shown = rows();
        // 表头排序只覆盖默认展示顺序，全选和采集仍使用原始名单。
        shown = s.order ? ctx.sortRows(shown, columns, s) : shown.sort(defaultAccountOrder);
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
          var payload = { scope: s.scope, group_id: s.scope === 'group' ? group.value : '', urls: s.scope === 'selected' ? Array.from(s.selected) : [], count: integer(count, '每账号条数', 100000), rate_count: integer(rateCount, '限流条数', 100000), rate_interval: n, incremental: incremental.checked, auto_download: autoAvailable && automatic.checked, date_start: startDate.value, date_end: endDate.value };
          if (autoAvailable) {
            if (cap.qualities.indexOf(quality.value) < 0 || cap.threads.indexOf(Number(threads.value)) < 0) throw new Error('下载选项已变化，请重新读取后核对');
            payload.quality = quality.value; payload.threads = Number(threads.value);
          }
          if (payload.auto_download) confirmAuto(payload, targets().length); else submit('collect', payload);
        } catch (e) { tell(e.message); }
      }, 'primary');
      var save = button('保存采集偏好', function () {
        if (busy() || s.saveUnknown) return;
        if (startDate.value && endDate.value && startDate.value > endDate.value) return tell('开始日期不能晚于结束日期');
        s.saving = true; updateLocks();
        var patch = { incremental: incremental.checked, date_start: startDate.value, date_end: endDate.value };
        if (autoAvailable) patch.auto_download = automatic.checked;
        post('/api/info-accounts/settings', patch).then(function () { s.saved = true; if (current()) tell('采集偏好已保存并核对；画质和线程仅用于本次任务。'); }).catch(function () { s.saveUnknown = true; if (current()) tell('设置保存结果未核实，请重新读取核对。'); }).finally(function () { s.saving = false; if (current()) updateLocks(); else if (typeof s.refresh === 'function') s.refresh(); });
      });
      var reread = button('重新读取设置', function () { load(true); });
      view = { auto: automatic, quality: quality, threads: threads, autoAvailable: autoAvailable, accounts: accounts, start: start, parse: parse, save: save, reread: reread, group: group, selected: selected, activity: h('div', { class: 'toolbar account-activity' }) };
      body.replaceChildren(
        h('section', { class: 'card' }, h('div', { class: 'row-title' }, '批量添加 / 解析'), parseText, h('div', { class: 'toolbar' }, parse)),
        h('section', { class: 'card' }, h('div', { class: 'toolbar' }, h('span', { class: 'row-title' }, '账号列表'), platform, button('全选当前平台', function () { rows().forEach(function (r) { s.selected.add(r.url); }); draw(); updateLocks(); }), button('取消当前平台选择', function () { rows().forEach(function (r) { s.selected.delete(r.url); }); draw(); updateLocks(); }), selected), tableHost),
        h('section', { class: 'card' }, h('div', { class: 'row-title' }, '采集设置'),
          h('div', { class: 'account-fields' }, field('采集范围', scope), field('采集分组', group), field('每账号条数', count), field('限流条数', rateCount), field('冷却秒数', interval), field('开始日期', startDate), field('结束日期', endDate), field('增量模式', incremental)),
          h('p', { class: 'small muted' }, cap.unlimited_note || '0 不限用户条数，仍受平台能力和本次安全预算约束。'),
          h('p', { class: 'small muted' }, '限流条数或冷却秒数为 0 时关闭主动冷却；同平台账号共享限流。条数和限流参数仅用于本次任务。'),
          h('p', { class: 'small muted' }, cap.pause_note || '暂停在下一检查点生效，在途请求返回前显示正在暂停。'),
          h('div', { class: 'account-fields' }, field('采集后自动下载', automatic), field('自动下载画质', quality), field('自动下载线程', threads)),
          h('p', { class: 'small' }, autoAvailable ? (cap.auto_download_note || '本批采集入库并核对后自动下载；下载失败不会撤销采集结果。') : (cap.auto_download_reason || '自动下载能力当前不可用；本次只采集入库，保存不会改动已有自动下载偏好。')),
          autoAvailable ? h('p', { class: 'small muted' }, (cap.download_note || '') + ' 线程为并行文件数，不是单文件分段；不能断点续传。画质和线程仅用于本次任务。') : null,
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
