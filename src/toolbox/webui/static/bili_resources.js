(function () {
  'use strict';
  var base = '/api/tools/bili/room/';
  var session = { data: null, input: '', busy: false, stale: false, sequence: 0,
    request: null, message: '', view: null };
  var waiting = ['submitting', 'submitted', 'running', 'awaiting_job', 'unknown'];

  function pending() { return session.request && waiting.indexOf(session.request.state) >= 0; }
  function newRequestId() {
    if (!window.crypto || !window.crypto.getRandomValues) throw new Error('浏览器不支持安全下载请求，请更换受支持的浏览器');
    var value = new Uint8Array(24);
    window.crypto.getRandomValues(value);
    return Array.prototype.map.call(value, function (n) { return n.toString(16).padStart(2, '0'); }).join('');
  }

  window.createBiliRoomResources = function (options) {
    var h = options.h, api = options.api, post = options.post;
    var room = h('input', { class: 'input grow', maxlength: '128', value: session.input,
      'aria-label': 'B站直播间号或 HTTPS 直播间链接', placeholder: '房间号或 https://live.bilibili.com/数字房间号' });
    var fetchBtn = h('button', { class: 'btn', type: 'button' }, '抓取资源');
    var downloadBtn = h('button', { class: 'btn primary', type: 'button' }, '下载已选 ZIP');
    var allBtn = h('button', { class: 'btn', type: 'button' }, '全选全部结果');
    var noneBtn = h('button', { class: 'btn', type: 'button' }, '全不选');
    var refreshBtn = h('button', { class: 'btn', type: 'button' }, '刷新结果');
    var clearBtn = h('button', { class: 'btn', type: 'button' }, '清空结果');
    var lookupBtn = h('button', { class: 'btn', type: 'button' }, '查询原下载状态');
    var info = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite', style: 'margin-top:6px' });
    var message = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite', style: 'margin-top:6px' });
    var rows = h('div', { style: 'margin-top:8px' });
    var pages = h('div', { class: 'toolbar', style: 'margin-top:8px' });
    var jobHost = h('div');
    var panel = h('div', null,
      h('div', { class: 'toolbar' }, room, fetchBtn, downloadBtn),
      h('div', { class: 'toolbar', style: 'margin-top:8px' }, allBtn, noneBtn, refreshBtn, clearBtn, lookupBtn),
      info, message, rows, pages, jobHost);
    var view = { render: render }, watched = '';
    session.view = view;
    function current() { return session.view === view; }
    function redraw() { if (session.view) session.view.render(); }
    function binding() { return { collection_id: session.data.collection_id, revision: session.data.revision }; }
    function errorText(error) { return error && error.message ? '：' + error.message : ''; }
    function locked() { return session.busy || pending(); }

    function change(operation, failure, accept) {
      if (!current() || session.busy) return;
      var sequence = ++session.sequence;
      session.busy = true;
      session.message = '';
      redraw();
      return Promise.resolve().then(operation).then(function (data) {
        if (sequence !== session.sequence) return;
        if (accept) accept(data); else session.data = data;
        session.stale = false;
      }).catch(function (error) {
        if (sequence !== session.sequence) return;
        session.stale = !!session.data;
        session.message = failure + errorText(error);
      }).finally(function () {
        if (sequence !== session.sequence) return;
        session.busy = false;
        redraw();
      });
    }

    function query(page) {
      if (!session.data || session.busy || !current()) return;
      return change(function () { return api(base + 'query?collection_id='
        + encodeURIComponent(session.data.collection_id) + '&page=' + page + '&page_size=100'); },
      '未能刷新资源结果，请重试或重新抓取');
    }

    function select(action, ids, checked) {
      if (!current() || locked() || session.stale || !session.data) return;
      var payload = binding();
      payload.action = action;
      payload.page = session.data.page;
      if (action === 'set') { payload.item_ids = ids; payload.selected = checked; }
      return change(function () { return post(base + 'select', payload); }, '未能确认勾选，请先刷新结果');
    }

    function acceptReceipt(receipt, request) {
      if (session.request !== request) return;
      if (!receipt || receipt.request_id !== request.request_id
          || waiting.concat(['done', 'error', 'cancelled']).indexOf(receipt.state) < 0) {
        request.state = 'unknown';
        session.message = '原下载状态尚未核实，请稍后查询原请求。';
        return;
      }
      var prior = request.state;
      request.state = receipt.state;
      if (typeof receipt.job === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(receipt.job)) request.job = receipt.job;
      if (prior === 'unknown') watched = '';
      session.message = request.state === 'done' ? '直播间资源已完成，可下载下方 ZIP。'
        : request.state === 'error' ? '直播间资源下载失败，可保留勾选结果重试。'
        : request.state === 'cancelled' ? '直播间资源下载已取消，可保留勾选结果重试。'
        : request.job ? '已接到原下载任务，可在下方查看进度。'
        : '原下载请求状态尚未核实；请稍后查询原请求，避免重复下载。';
    }

    function lookup(request, job) {
      if (!request || request.state === 'submitting' || request.lookupBusy) return;
      var serial = request.lookup = (request.lookup || 0) + 1;
      request.lookupBusy = true;
      redraw();
      api(base + 'request-state?request_id=' + encodeURIComponent(request.request_id)).then(function (receipt) {
        if (session.request !== request || serial !== request.lookup) return;
        acceptReceipt(receipt, request);
        if (job && receipt.state === 'done') session.message = (job.result || {}).summary || session.message;
        if (job && waiting.indexOf(receipt.state) >= 0) session.message = '后台仍在核对下载终态，请稍后查询原下载状态。';
      }).catch(function (error) {
        if (session.request !== request || serial !== request.lookup) return;
        request.state = 'unknown';
        session.message = '下载状态尚未核实，请稍后查询原请求' + errorText(error);
      }).finally(function () {
        if (session.request !== request || serial !== request.lookup) return;
        request.lookupBusy = false;
        redraw();
      });
    }

    function watch() {
      var request = session.request;
      if (!current() || !panel.isConnected || !request || !request.job
          || request.state === 'submitting' || request.state === 'unknown' || watched === request.job) return;
      watched = request.job;
      function owns() { return current() && panel.isConnected && session.request === request; }
      options.watchJob(jobHost, request.job, function () {}, { cancelable: true,
        clearPollErrorOnSuccess: true,
        onSettled: function (job) { if (owns()) lookup(request, job); },
        onPollError: function () {
          if (!owns()) return;
          request.lookup = (request.lookup || 0) + 1;
          request.lookupBusy = false;
          request.state = 'unknown';
          watched = '';
          session.message = '任务进度暂时无法确认。请查询原下载状态，避免重复下载。';
          redraw();
        }
      });
    }

    room.addEventListener('input', function () { if (current()) session.input = room.value; });
    fetchBtn.addEventListener('click', function () {
      if (!current() || locked()) return;
      if (!room.value.trim()) { room.focus(); options.toast('请填写直播间号或链接', 'warning'); return; }
      session.input = room.value;
      var payload = session.data && !session.stale ? binding() : {};
      payload.room = room.value.trim();
      return change(function () { return post(base + 'fetch', payload); }, '抓取资源失败', function (data) {
        session.data = data;
        session.request = null;
        watched = '';
        jobHost.replaceChildren();
        session.message = '资源已抓取，请核对分段状态与勾选结果。';
      });
    });
    allBtn.addEventListener('click', function () { select('all'); });
    noneBtn.addEventListener('click', function () { select('none'); });
    refreshBtn.addEventListener('click', function () { if (session.data) query(session.data.page); });
    clearBtn.addEventListener('click', function () {
      if (!current() || locked() || session.stale || !session.data) return;
      var payload = binding();
      return change(function () { return post(base + 'clear', payload); }, '清空结果失败', function () {
        session.data = null;
        session.request = null;
        watched = '';
        jobHost.replaceChildren();
        session.message = '结果已清空。';
      });
    });
    lookupBtn.addEventListener('click', function () {
      if (!current() || session.busy || !session.request || session.request.state === 'submitting') return;
      lookup(session.request);
    });
    downloadBtn.addEventListener('click', function () {
      if (!current() || locked() || session.stale || !session.data || !session.data.selected_count
          || session.data.selected_count > session.data.download_limit) return;
      var request;
      try { request = { request_id: newRequestId(), state: 'submitting', job: '', lookup: 0 }; }
      catch (error) { options.toast(error.message, 'error'); return; }
      var payload = binding();
      payload.request_id = request.request_id;
      session.request = request;
      jobHost.replaceChildren();
      watched = '';
      session.message = '正在提交下载，请等待回执。';
      redraw();
      post(base + 'download', payload).then(function (receipt) {
        if (session.request !== request) return;
        acceptReceipt(receipt, request);
        redraw();
      }).catch(function (error) {
        if (session.request !== request) return;
        request.state = 'unknown';
        session.message = '未能确认下载回执，请查询原下载状态' + errorText(error);
        redraw();
      });
    });

    function render() {
      if (!current()) return;
      var data = session.data, disabled = locked();
      room.disabled = fetchBtn.disabled = disabled;
      downloadBtn.disabled = disabled || session.stale || !data || !data.download_available
        || !data.selected_count || data.selected_count > data.download_limit;
      allBtn.disabled = noneBtn.disabled = clearBtn.disabled = disabled || session.stale || !data;
      refreshBtn.disabled = session.busy || !data;
      lookupBtn.disabled = session.busy || !session.request || session.request.state === 'submitting'
        || !!session.request.lookupBusy;
      info.textContent = data ? '房间 ' + data.room + ' · 共 ' + data.total + ' 个资源 · 已选 '
        + data.selected_count + ' 个 · 每次最多 ' + data.download_limit + ' 个'
        : '公共图片可直接抓取；直播间表情使用全局账户状态。勾选后生成一个 ZIP，完成后下载到本机。';
      message.textContent = session.busy ? '正在处理，请稍候…' : session.message;
      if (!data) { rows.replaceChildren(); pages.replaceChildren(); return; }
      var labels = { ok: '已完成', partial: '部分完成', empty: '无资源', error: '失败', auth_required: '未抓取（无可用账户状态）' };
      var detail = h('div', { class: 'muted small', style: 'margin-bottom:8px' },
        '公共图片：' + (labels[data.segments.public] || '待核实') + '；直播间表情：'
        + (labels[data.segments.emotes] || '待核实')
        + ((data.notes || []).length ? '。' + data.notes.join('；') : ''));
      var body = h('tbody');
      (data.items || []).forEach(function (item) {
        var check = h('input', { type: 'checkbox', checked: item.selected,
          disabled: disabled || session.stale, 'aria-label': '选择 ' + item.name });
        check.addEventListener('change', function () { select('set', [item.id], check.checked); });
        body.appendChild(h('tr', null, h('td', null, check),
          h('td', { style: 'overflow-wrap:anywhere' }, item.name),
          h('td', { class: 'muted small' }, item.section === 'public' ? '公共图片' : '直播间表情')));
      });
      rows.replaceChildren(detail, h('div', { class: 'table-wrap' },
        h('table', { class: 'db-table' }, h('thead', null, h('tr', null,
          h('th', { style: 'width:32px' }, ''), h('th', null, '资源 / 目录'), h('th', null, '类型'))), body)));
      var previous = h('button', { class: 'btn', type: 'button', disabled: session.busy || data.page <= 1 }, '上一页');
      var next = h('button', { class: 'btn', type: 'button', disabled: session.busy || data.page >= data.pages }, '下一页');
      previous.addEventListener('click', function () { query(data.page - 1); });
      next.addEventListener('click', function () { query(data.page + 1); });
      pages.replaceChildren(h('span', { class: 'page-text' }, '第 ' + data.page + ' / ' + data.pages + ' 页'), previous, next);
      setTimeout(watch, 0);
    }
    render();
    setTimeout(watch, 0);
    return panel;
  };
}());
