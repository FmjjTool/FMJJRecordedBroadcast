(function () {
  'use strict';
  var state = { data: null, room: '', busy: false, stale: false, generation: 0,
    message: '', request: null, view: null, accountId: '', roomVersion: 0 };
  var base = '/api/tools/douyin-emoji/';

  function accountRoom(value) {
    return typeof value === 'string' && /^[1-9][0-9]{7,21}$/.test(value);
  }

  function accountSnapshot(data) {
    if (!data || data.complete !== true || !Array.isArray(data.accounts)
        || data.accounts.length > 2000 || typeof data.revision !== 'string'
        || !/^[0-9a-f]{64}$/.test(data.revision)) throw new Error('invalid account snapshot');
    var seen = new Set(), rows = [];
    data.accounts.forEach(function (account) {
      if (!account || typeof account !== 'object' || typeof account.platform !== 'string') {
        throw new Error('invalid account row');
      }
      if (account.platform !== 'douyin') return;
      if (typeof account.id !== 'string' || !/^acc_[0-9a-f]{12}$/.test(account.id)
          || seen.has(account.id) || (account.ambiguous !== undefined && account.ambiguous !== false)
          || typeof account.name !== 'string' || account.name.length > 300
          || /[\u0000-\u001f\u007f\u0085\u2028\u2029\ud800-\udfff]/u.test(account.name)) {
        throw new Error('invalid account identity');
      }
      seen.add(account.id);
      var room = account.live_room;
      var direct = room === '' && typeof account.url === 'string'
        && /^https?:\/\/live\.douyin\.com\/[1-9][0-9]{7,21}\/?(?:\?[^#\s]*)?$/.test(account.url);
      rows.push({ id: account.id, name: account.name || '未命名账号',
        room: accountRoom(room) ? room : '', direct: direct,
        error: room === '' ? '尚未配置直播间' : '直播间信息无效' });
    });
    return { revision: data.revision, rows: rows };
  }

  function requestId() {
    if (!window.crypto || !window.crypto.getRandomValues) {
      throw new Error('浏览器不支持安全请求标识，请使用受支持的浏览器');
    }
    var bytes = new Uint8Array(24);
    window.crypto.getRandomValues(bytes);
    return Array.prototype.map.call(bytes, function (n) {
      return n.toString(16).padStart(2, '0');
    }).join('');
  }

  function pending() {
    return state.request && ['submitting', 'submitted', 'running', 'awaiting_job', 'unknown']
      .indexOf(state.request.state) !== -1;
  }

  window.createDouyinEmojiCard = function (options) {
    var h = options.h, post = options.post, api = options.api;
    var room = h('input', { class: 'input grow', value: state.room, maxlength: '128',
      'aria-label': '直播间号或 HTTPS 直播间链接',
      placeholder: '直播间号或 https://live.douyin.com/数字房间号' });
    var accountSelect = h('select', { class: 'select grow', 'aria-label': '已存抖音账号',
      style: 'min-width:0;max-width:100%' });
    var accountRefresh = h('button', { class: 'btn', type: 'button' }, '刷新账号');
    var accountInfo = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite' });
    var accounts = null, accountLoading = false, accountParsing = false;
    var accountSequence = 0, accountLoadSequence = 0;
    var accountMessage = '选择已存账号可填入直播间，也可手动填写。';
    var fetchBtn = h('button', { class: 'btn', type: 'button' }, '拉取并追加');
    var downloadBtn = h('button', { class: 'btn primary', type: 'button' }, '下载已选');
    var refreshBtn = h('button', { class: 'btn', type: 'button' }, '刷新结果');
    var allBtn = h('button', { class: 'btn', type: 'button' }, '全选全部结果');
    var pageBtn = h('button', { class: 'btn', type: 'button' }, '选中本页');
    var noneBtn = h('button', { class: 'btn', type: 'button' }, '全不选');
    var clearBtn = h('button', { class: 'btn', type: 'button' }, '清空结果');
    var reconnectBtn = h('button', { class: 'btn', type: 'button' }, '查询原下载状态');
    var info = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite',
      style: 'margin-top:6px' });
    var message = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite',
      style: 'margin-top:6px' });
    var listHost = h('div', { style: 'margin-top:8px' });
    var pagination = h('div', { class: 'toolbar', style: 'margin-top:8px' });
    var jobHost = h('div');
    var card = h('div', { class: 'card', style: 'margin-bottom:12px' },
      h('div', { class: 'row-title' }, '抖音会员表情'),
      h('div', { class: 'toolbar', style: 'margin-top:8px' },
        h('label', { class: 'small', style: 'display:flex;align-items:center;gap:8px;flex:1;min-width:0' },
          '已存账号', accountSelect), accountRefresh),
      accountInfo,
      h('div', { class: 'toolbar', style: 'margin-top:8px' }, room, fetchBtn, downloadBtn),
      h('div', { class: 'toolbar', style: 'margin-top:8px' },
        allBtn, pageBtn, noneBtn, refreshBtn, clearBtn, reconnectBtn),
      info, message, listHost, pagination, jobHost);
    var view = { card: card, render: render };
    state.view = view;
    var watchedJob = '';

    function current() { return state.view === view; }
    function redraw() { if (state.view) state.view.render(); }
    function locked() { return state.busy || pending(); }
    function binding() {
      return { collection_id: state.data.collection_id, revision: state.data.revision };
    }
    function notice(error, fallback) {
      state.message = fallback + (error && error.message ? '：' + error.message : '');
      redraw();
    }

    function accountOptions() {
      accountSelect.replaceChildren(h('option', { value: '' }, '手动填写直播间'));
      if (!accounts) return;
      accounts.rows.forEach(function (account) {
        accountSelect.appendChild(h('option', { value: account.id }, account.name + ' · '
          + (account.room || (account.direct ? '从直播链接读取' : account.error))));
      });
      accountSelect.value = accounts.rows.some(function (account) { return account.id === state.accountId; })
        ? state.accountId : '';
    }

    function chooseAccount(id) {
      if (!current() || locked() || accountLoading) return;
      var account = accounts && accounts.rows.find(function (row) { return row.id === id; });
      var sequence = ++accountSequence, version = ++state.roomVersion;
      var generation = state.generation;
      state.accountId = account ? account.id : '';
      state.room = room.value = account ? account.room : '';
      accountSelect.value = state.accountId;
      accountParsing = false;
      accountMessage = account ? (account.room ? '已填入所选账号的直播间。'
        : '此账号' + account.error + '，可手动填写直播间。')
        : '可手动填写直播间号或 HTTPS 直播间链接。';
      if (!account || !account.direct) { redraw(); return; }
      var revision = accounts.revision;
      accountParsing = true;
      accountMessage = '直播间读取中…';
      redraw();
      function ownsSelection() {
        return current() && card.isConnected && sequence === accountSequence
          && state.roomVersion === version && state.accountId === account.id
          && state.generation === generation && !locked();
      }
      Promise.resolve().then(function () {
        if (!ownsSelection()) return null;
        return post('/api/account-config/parse-room', { id: account.id, revision: revision, text: '' });
      }).then(function (result) {
        if (!ownsSelection()) return;
        if (!result || result.ok !== true || result.status !== 'complete'
            || result.source !== 'account' || result.id !== account.id || result.revision !== revision
            || !accountRoom(result.room)) throw new Error('invalid room result');
        state.room = room.value = result.room;
        accountMessage = '已填入所选账号的直播间。';
      }).catch(function () {
        if (ownsSelection()) accountMessage = '直播间无法读取，请刷新账号后重选，或手动填写。';
      }).finally(function () {
        if (!current() || sequence !== accountSequence) return;
        if (!ownsSelection()) accountMessage = '直播间读取已中止，请重新选择账号。';
        accountParsing = false;
        redraw();
      });
    }

    function loadAccounts() {
      if (!current() || accountLoading || accountParsing) return;
      var sequence = ++accountLoadSequence, version = state.roomVersion;
      var generation = state.generation, selectedId = state.accountId;
      accountLoading = true;
      accountMessage = '账号读取中…';
      redraw();
      function ownsRead() { return current() && card.isConnected && sequence === accountLoadSequence; }
      function canFill() {
        return version === state.roomVersion && selectedId === state.accountId
          && generation === state.generation && !locked();
      }
      Promise.resolve().then(function () { return api('/api/account-config/overview'); })
        .then(function (data) {
          if (!ownsRead()) return;
          accounts = accountSnapshot(data);
          accountOptions();
          accountLoading = false;
          accountMessage = accounts.rows.length ? '已读取 ' + accounts.rows.length + ' 个抖音账号，可选择填入直播间。'
            : '尚未保存抖音账号，可手动填写直播间。';
          if (selectedId && canFill()) chooseAccount(selectedId);
        }).catch(function () {
          if (!ownsRead()) return;
          accounts = null;
          accountOptions();
          if (selectedId && canFill()) {
            state.accountId = ''; state.room = room.value = ''; ++state.roomVersion;
          }
          accountMessage = '账号配置无法完整读取，请刷新账号；也可手动填写直播间。';
        }).finally(function () {
          if (!ownsRead()) return;
          accountLoading = false;
          redraw();
        });
    }

    function run(operation, fallback, changed) {
      if (state.busy) return Promise.resolve();
      var generation = ++state.generation;
      state.busy = true;
      state.message = '';
      redraw();
      return Promise.resolve().then(operation).then(function (data) {
        if (generation !== state.generation) return;
        state.data = data;
        state.stale = false;
        state.message = changed || '';
      }).catch(function (error) {
        if (generation !== state.generation) return;
        state.stale = !!state.data;
        notice(error, fallback);
      }).finally(function () {
        if (generation !== state.generation) return;
        state.busy = false;
        redraw();
      });
    }

    function query(page) {
      if (!state.data || state.busy) return;
      var url = base + 'query?collection_id=' + encodeURIComponent(state.data.collection_id)
        + '&page=' + page + '&page_size=200';
      return run(function () { return api(url); }, '未能刷新表情结果');
    }

    function select(action, ids, selected) {
      if (!state.data || locked() || state.stale) return;
      var payload = binding();
      payload.action = action;
      payload.page = state.data.page;
      if (action === 'set') { payload.item_ids = ids; payload.selected = selected; }
      return run(function () { return post(base + 'select', payload); },
        '未能确认选择，请先刷新结果');
    }

    function watch() {
      var request = state.request;
      if (!current() || !card.isConnected || !request || !request.job
          || request.state === 'unknown' || request.state === 'submitting'
          || watchedJob === request.job) return;
      watchedJob = request.job;
      function ownsWatch() { return current() && card.isConnected && state.request === request; }
      options.watchJob(jobHost, request.job, function () {},
      { cancelable: true, clearPollErrorOnSuccess: true,
        onSettled: function (job) {
          if (!ownsWatch()) return;
          var lookup = request.lookup = (request.lookup || 0) + 1;
          api(base + 'request-state?request_id=' + encodeURIComponent(request.request_id))
            .then(function (receipt) {
              if (!ownsWatch() || lookup !== request.lookup) return;
              acceptReceipt(receipt, request);
              if (receipt.state === 'done') state.message = (job.result || {}).summary || '表情下载已完成';
              if (receipt.state === 'error') state.message = '表情下载失败：' + (job.error || '请重试');
              if (receipt.state === 'cancelled') state.message = '表情下载已取消；可保留勾选结果重新下载。';
              if (pending()) state.message = '后台仍在核对原下载任务，请稍后查询原下载状态。';
              redraw();
            }).catch(function () {
              if (!ownsWatch() || lookup !== request.lookup) return;
              request.state = 'unknown';
              state.message = '下载终态尚未核实。请查询原下载状态，避免重复提交。';
              redraw();
            });
        },
        onPollError: function () {
          if (!ownsWatch()) return;
          request.lookup = (request.lookup || 0) + 1;
          request.state = 'unknown';
          state.message = '下载状态暂时无法确认。请查询原下载状态，避免重复提交。';
          watchedJob = '';
          redraw();
        }
      });
    }

    function acceptReceipt(receipt, request) {
      if (state.request !== request) return;
      var previousJob = request.job;
      var wasUnknown = request.state === 'unknown';
      request.state = receipt.state || 'unknown';
      if (receipt.job) request.job = receipt.job;
      state.message = request.job ? '已接到原下载任务，可在下方查看进度。'
        : '原请求状态尚未确认。可稍后再次查询；不会自动重新提交下载。';
      if (wasUnknown || previousJob !== request.job) watchedJob = '';
      redraw();
    }

    room.addEventListener('input', function () {
      state.room = room.value; state.accountId = ''; ++state.roomVersion; ++accountSequence;
      accountSelect.value = ''; accountParsing = false;
      accountMessage = '当前使用手动填写的直播间。';
      redraw();
    });
    accountSelect.addEventListener('change', function () { chooseAccount(accountSelect.value); });
    accountSelect.addEventListener('wheel', function () { accountSelect.blur(); }, { passive: true });
    accountRefresh.addEventListener('click', function () { if (!locked()) loadAccounts(); });
    fetchBtn.addEventListener('click', function () {
      if (locked() || state.stale || accountParsing) return;
      if (!room.value.trim()) { room.focus(); options.toast('请填写直播间号或链接', 'warning'); return; }
      state.room = room.value;
      var payload = state.data ? binding() : {};
      payload.room = state.room.trim();
      run(function () { return post(base + 'fetch', payload); },
        '拉取未完成，已有结果保留', '拉取完成，新增表情已追加并默认选中。');
    });
    allBtn.addEventListener('click', function () { select('all'); });
    pageBtn.addEventListener('click', function () {
      if (state.data) select('set', state.data.items.map(function (item) { return item.id; }), true);
    });
    noneBtn.addEventListener('click', function () { select('none'); });
    refreshBtn.addEventListener('click', function () { if (!pending()) query(1); });
    clearBtn.addEventListener('click', function () {
      if (!state.data || locked()) return;
      if (state.stale) {
        state.data = null; state.stale = false; state.request = null;
        state.message = '已放弃失效或未确认的结果，可重新拉取。';
        redraw(); return;
      }
      var generation = ++state.generation;
      state.busy = true; redraw();
      post(base + 'clear', binding()).then(function () {
        if (generation !== state.generation) return;
        state.data = null; state.stale = false; state.request = null; state.message = '已清空本次表情结果。';
      }).catch(function (error) {
        if (generation !== state.generation) return;
        state.stale = true; notice(error, '未能确认清空，请刷新结果');
      }).finally(function () {
        if (generation === state.generation) { state.busy = false; redraw(); }
      });
    });
    downloadBtn.addEventListener('click', function () {
      if (!state.data || locked() || state.stale || !state.data.selected_count
          || state.data.selected_count > (state.data.download_limit || 300)
          || !state.data.download_available) return;
      var request;
      try {
        request = Object.assign(binding(), { request_id: requestId(), state: 'submitting' });
      } catch (error) { notice(error, '无法创建下载请求'); return; }
      state.request = request; redraw();
      post(base + 'download', { collection_id: request.collection_id,
        revision: request.revision, request_id: request.request_id })
        .then(function (receipt) { acceptReceipt(receipt, request); })
        .catch(function () {
          if (state.request !== request) return;
          request.state = 'unknown';
          state.message = '未收到下载提交回执。请查询原下载状态，避免重复提交。';
          redraw();
        });
    });
    reconnectBtn.addEventListener('click', function () {
      if (!state.request || state.busy || state.request.state === 'submitting') return;
      var request = state.request;
      var lookup = request.lookup = (request.lookup || 0) + 1;
      state.busy = true; redraw();
      api(base + 'request-state?request_id=' + encodeURIComponent(request.request_id))
        .then(function (receipt) {
          if (lookup === request.lookup) acceptReceipt(receipt, request);
        })
        .catch(function (error) {
          if (state.request === request && lookup === request.lookup) notice(error, '仍无法确认原下载状态，请稍后再查');
        })
        .finally(function () { state.busy = false; redraw(); });
    });

    function render() {
      if (!current()) return;
      var data = state.data, disabled = locked();
      if (!state.request) { watchedJob = ''; jobHost.replaceChildren(); }
      if (disabled && accountParsing) {
        ++accountSequence;
        accountParsing = false;
        accountMessage = '直播间读取已中止，请重新选择账号。';
      }
      accountSelect.disabled = disabled || accountLoading || accountParsing || !accounts || !accounts.rows.length;
      accountRefresh.disabled = disabled || accountLoading || accountParsing;
      accountRefresh.textContent = accountLoading ? '读取中…' : '刷新账号';
      accountInfo.textContent = accountMessage;
      room.disabled = disabled;
      fetchBtn.disabled = disabled || state.stale || accountParsing;
      fetchBtn.textContent = state.busy ? '处理中…' : '拉取并追加';
      downloadBtn.disabled = disabled || state.stale || !data || !data.selected_count
        || data.selected_count > (data.download_limit || 300)
        || !data.download_available;
      downloadBtn.textContent = '下载已选' + (data ? '（' + data.selected_count + '）' : '');
      allBtn.disabled = pageBtn.disabled = noneBtn.disabled = disabled || state.stale || !data || !data.total;
      clearBtn.disabled = disabled || !data;
      clearBtn.textContent = state.stale ? '放弃当前结果' : '清空结果';
      refreshBtn.disabled = disabled || !data;
      reconnectBtn.disabled = state.busy || !state.request || state.request.state === 'submitting';
      reconnectBtn.classList.toggle('hidden', !state.request);
      message.textContent = state.message;
      info.textContent = data
        ? '累计 ' + data.total + ' 个表情 · 已选 ' + data.selected_count + ' 个 · '
          + data.rooms + ' 个直播间' + (data.describe ? ' · ' + data.describe : '')
          + ' · 每次最多 300 个，原图累计最多 64 MiB'
          + (data.selected_count > (data.download_limit || 300) ? ' · 请减少勾选后分批下载' : '')
          + (!data.download_available ? ' · 下载输出暂不可用，已保留勾选结果' : '')
        : '填写直播间并拉取表情，可继续追加其他房间；相同图片会自动去重。';
      listHost.replaceChildren(); pagination.replaceChildren();
      if (!data || !data.total) {
        listHost.appendChild(h('div', { class: 'empty' }, data
          ? '该直播间未返回会员表情，可追加其他房间。' : '尚未拉取会员表情。'));
      } else {
        var list = h('div', { class: 'artifact-list' });
        data.items.forEach(function (item) {
          var box = h('input', { type: 'checkbox', checked: item.selected,
            disabled: disabled || state.stale, 'aria-label': '选择表情：' + item.name });
          box.addEventListener('change', function () { select('set', [item.id], box.checked); });
          list.appendChild(h('label', { class: 'artifact-row' }, box,
            h('span', { class: 'artifact-name' }, item.name)));
        });
        listHost.appendChild(list);
        var first = h('button', { class: 'btn', type: 'button',
          disabled: disabled || data.page <= 1 }, '首页');
        var previous = h('button', { class: 'btn', type: 'button',
          disabled: disabled || data.page <= 1 }, '上一页');
        var next = h('button', { class: 'btn', type: 'button',
          disabled: disabled || data.page >= data.pages }, '下一页');
        var last = h('button', { class: 'btn', type: 'button',
          disabled: disabled || data.page >= data.pages }, '末页');
        first.addEventListener('click', function () { query(1); });
        previous.addEventListener('click', function () { query(data.page - 1); });
        next.addEventListener('click', function () { query(data.page + 1); });
        last.addEventListener('click', function () { query(data.pages); });
        pagination.appendChild(first);
        pagination.appendChild(previous);
        pagination.appendChild(h('span', { class: 'muted small' },
          '第 ' + data.page + ' / ' + data.pages + ' 页 · 共 ' + data.total + ' 条'));
        pagination.appendChild(next);
        pagination.appendChild(last);
      }
      watch();
    }
    accountOptions();
    render();
    Promise.resolve().then(loadAccounts);
    Promise.resolve().then(watch);
    return card;
  };
}());
