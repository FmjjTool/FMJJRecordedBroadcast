(function () {
  'use strict';

  var activeWindow = null;
  var base = '/api/account-config/';
  var moduleNames = { info: '信息获取', tracker: '网媒账号', music: '音乐账号', fan_groups: '粉丝群', live: '直播绑定' };
  var moduleKeys = Object.keys(moduleNames);
  function byModule(value) { var result = {}; moduleKeys.forEach(function (key) { result[key] = typeof value === 'function' ? value() : value; }); return result; }

  window.openAccountConfig = function (deps) {
    if (activeWindow && activeWindow.dialog.open) {
      activeWindow.dialog.focus();
      return activeWindow.dialog;
    }
    if (!deps || typeof deps.h !== 'function' || typeof deps.api !== 'function' || typeof deps.post !== 'function') {
      throw new Error('账号配置缺少界面服务');
    }
    activeWindow = createWindow(deps);
    activeWindow.open();
    return activeWindow.dialog;
  };

  function createWindow(deps) {
    var h = deps.h;
    var state = {
      tab: 'tracker', data: null, loading: false, busy: false, readSeq: 0,
      error: '', notice: '', needsRead: false,
      selected: byModule(''), query: byModule(''), page: byModule(1),
      scope: byModule('all'), adding: byModule(false),
      additions: byModule(emptyAddition), drafts: {}, lookupSeq: 0, listSeq: 0, receipts: [],
      groupDraft: { gid: '', name: '', originalGid: '', originalName: '' },
      refs: {}, confirm: null, roomSeq: 0, roomPending: null, roomUpdate: null
    };
    var dialog = h('dialog', { class: 'ac-dialog', 'aria-labelledby': 'ac-title', tabindex: '-1' });
    var title = h('h2', { id: 'ac-title', class: 'ac-title', text: '账号配置' });
    var refreshButton = button('刷新', function () { refresh(); });
    var closeButton = button('关闭', requestClose);
    var tabs = h('div', { class: 'ac-tabs', role: 'tablist', 'aria-label': '账号配置分类' });
    var feedback = h('div', { class: 'ac-feedback', 'aria-live': 'polite', 'aria-atomic': 'true' });
    var body = h('div', { class: 'ac-body', id: 'ac-panel', role: 'tabpanel', tabindex: '0' });
    var dirtyLabel = h('span', { class: 'ac-dirty small' });
    var footer = h('div', { class: 'ac-footer' }, dirtyLabel, h('span', { class: 'small muted', text: '更改分别保存' }));
    dialog.append(
      h('div', { class: 'ac-header' }, title, h('div', { class: 'ac-actions' }, refreshButton, closeButton)),
      tabs, feedback, body, footer
    );
    var instance = { dialog: dialog, open: open };

    dialog.addEventListener('cancel', function (event) { event.preventDefault(); requestClose(); });
    dialog.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && !state.confirm) { event.preventDefault(); requestClose(); }
    });
    dialog.addEventListener('close', dispose);

    function emptyAddition() { return { name: '', url: '', group_ids: [], kind: '' }; }
    function locked() { return state.busy || state.loading; }
    function extraDirty(draft) { return draft.kind !== draft.originalKind || draft.liveRoom !== draft.originalLiveRoom || draft.liveEnabled !== draft.originalLiveEnabled; }
    function alive() { return activeWindow === instance && dialog.isConnected && dialog.open; }
    function list(value) { return Array.isArray(value) ? value.map(String) : []; }
    function same(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
    function profileDirty(draft) { return draft.name !== draft.originalName || draft.url !== draft.originalUrl; }
    function groupsDirty(draft) { return !same(draft.group_ids, draft.originalGroups); }
    function additionDirty(draft) { return !!(draft.name || draft.url || draft.group_ids.length || draft.kind); }
    function groupDirty() {
      var draft = state.groupDraft;
      return draft.gid !== draft.originalGid || draft.name !== draft.originalName;
    }
    function hasDirty() {
      return moduleKeys.some(function (key) { return additionDirty(state.additions[key]); }) || groupDirty() ||
        Object.keys(state.drafts).some(function (id) { return profileDirty(state.drafts[id]) || groupsDirty(state.drafts[id]) || extraDirty(state.drafts[id]); });
    }
    function markDirty() { dirtyLabel.textContent = hasDirty() ? '有未保存修改' : ''; }
    function button(text, action, variant, disabled) {
      return h('button', { type: 'button', class: 'btn' + (variant ? ' ' + variant : ''), text: text,
        disabled: !!disabled, onclick: action });
    }
    function paragraph(text, className) { return h('p', { class: className || 'ac-note small muted', text: text }); }
    function field(label, input) {
      return h('div', { class: 'ac-field' }, h('label', { for: input.id, text: label }), input);
    }
    function textInput(id, value, onInput, options) {
      options = options || {};
      return h('input', { id: id, type: options.type || 'text', value: value, maxlength: options.maxlength || 120,
        autocomplete: 'off', disabled: locked() || options.disabled, placeholder: options.placeholder || '',
        oninput: function (event) { cancelRoomParse(); state.lookupSeq += 1; onInput(event.target.value); markDirty(); } });
    }
    function cancelRoomParse() {
      state.roomSeq += 1;
      if (state.roomPending) {
        state.roomPending.draft.roomMessage = '输入或页面已变化，提取结果未应用；可重新提取或手工填写。';
        state.roomPending = null;
      }
      if (state.roomUpdate) state.roomUpdate();
    }
    function safeReason(error) {
      var message = error && error.message ? String(error.message) : '';
      if (!message) return '配置未变化，请刷新核对';
      if (/cookie|token|authorization|traceback|[a-z]:[\/]|\\/i.test(message)) {
        return '服务暂不可用，请刷新核对后重试';
      }
      return message.slice(0, 400);
    }
    function groupOrder() {
      var groups = state.data ? state.data.groups : {};
      var order = state.data ? list(state.data.group_order) : [];
      return order.filter(function (gid, index) { return Object.prototype.hasOwnProperty.call(groups, gid) && order.indexOf(gid) === index; })
        .concat(Object.keys(groups).filter(function (gid) { return order.indexOf(gid) < 0; }));
    }
    function getAccount(id) {
      return state.data && state.data.accounts.find(function (account) { return account.id === id; });
    }
    function draftFor(account) {
      if (!state.drafts[account.id]) {
        state.drafts[account.id] = { name: account.name, url: account.url, group_ids: account.group_ids.slice(),
          originalName: account.name, originalUrl: account.url, originalGroups: account.group_ids.slice(),
          kind: account.collection_kind, originalKind: account.collection_kind,
          liveRoom: account.live_room, originalLiveRoom: account.live_room,
          liveEnabled: account.modules.indexOf('live') >= 0, originalLiveEnabled: account.modules.indexOf('live') >= 0 };
      }
      return state.drafts[account.id];
    }
    function applyOverview(raw) {
      if (!raw || raw.complete !== true || !/^[0-9a-f]{64}$/.test(raw.revision || '') || !Array.isArray(raw.accounts) || !raw.groups || typeof raw.groups !== 'object' || Array.isArray(raw.groups)) {
        state.needsRead = true;
        throw new Error('账号列表内容不完整，请刷新重试');
      }
      state.data = { accounts: raw.accounts.map(function (account) {
        return { id: String(account.id || ''), name: String(account.name || ''), url: String(account.url || ''),
          platform: String(account.platform || ''), platform_name: String(account.platform_name || account.platform || ''),
          modules: list(account.modules), allowed_modules: list(account.allowed_modules), other_uses: list(account.other_uses),
          group_ids: list(account.group_ids), profile_editable: account.profile_editable === true, ambiguous: account.ambiguous === true,
          collection_kind: String(account.collection_kind || ''), live_room: String(account.live_room || ''), uses: account.uses || {} };
      }), groups: raw.groups, group_order: list(raw.group_order), revision: raw.revision, capabilities: raw.capabilities || {} };
      state.data.accounts.forEach(function (account) {
        var draft = state.drafts[account.id];
        if (!draft) return;
        if (!profileDirty(draft)) {
          draft.name = draft.originalName = account.name;
          draft.url = draft.originalUrl = account.url;
        }
        if (!extraDirty(draft)) {
          draft.kind = draft.originalKind = account.collection_kind;
          draft.liveRoom = draft.originalLiveRoom = account.live_room;
          draft.liveEnabled = draft.originalLiveEnabled = account.modules.indexOf('live') >= 0;
        }
        if (!groupsDirty(draft)) {
          draft.group_ids = account.group_ids.slice();
          draft.originalGroups = account.group_ids.slice();
        }
      });
      if (!groupDirty() && state.groupDraft.originalGid) {
        var gid = state.groupDraft.originalGid;
        if (Object.prototype.hasOwnProperty.call(state.data.groups, gid)) {
          state.groupDraft.name = state.groupDraft.originalName = String(state.data.groups[gid]);
        } else state.groupDraft = { gid: '', name: '', originalGid: '', originalName: '' };
      }
      moduleKeys.forEach(function (module) {
        if (!getAccount(state.selected[module])) {
          var first = eligibleAccounts(module)[0];
          state.selected[module] = first ? first.id : '';
        }
      });
    }
    function eligibleAccounts(module) {
      return state.data ? state.data.accounts.filter(function (account) {
        return account.modules.indexOf(module) >= 0 || account.allowed_modules.indexOf(module) >= 0;
      }) : [];
    }
    function open() {
      document.body.appendChild(dialog);
      if (typeof dialog.show === 'function') dialog.show();
      else dialog.setAttribute('open', '');
      render();
      refresh();
    }
    function dispose() {
      cancelRoomParse();
      state.readSeq += 1; state.lookupSeq += 1; state.listSeq += 1;
      if (state.confirm) state.confirm.cancel();
      dialog.remove();
      if (activeWindow === instance) activeWindow = null;
    }
    async function requestClose() {
      if (state.busy) return;
      if (hasDirty() && !await ask('放弃修改', '账号配置中还有未保存的输入。关闭后将放弃这些修改，已保存的内容不受影响。', '放弃修改', true)) return;
      if (dialog.open) dialog.close();
      else dispose();
    }
    function ask(titleText, contentText, actionText, danger) {
      if (state.confirm || !alive()) return Promise.resolve(false);
      return new Promise(function (resolve) {
        var previousFocus = document.activeElement;
        var box = h('dialog', { class: 'ac-confirm', 'aria-labelledby': 'ac-confirm-title', 'aria-describedby': 'ac-confirm-body' });
        var cancel = button('取消', function () { finish(false); });
        var confirm = button(actionText, function () { finish(true); }, danger ? 'danger' : 'primary');
        var finished = false;
        function finish(value) {
          if (finished) return;
          finished = true;
          state.confirm = null;
          if (box.open) box.close();
          box.remove();
          if (previousFocus && previousFocus.isConnected) previousFocus.focus();
          resolve(value);
        }
        box.append(h('h3', { id: 'ac-confirm-title', text: titleText }),
          h('p', { id: 'ac-confirm-body', text: contentText }),
          h('div', { class: 'ac-confirm-actions' }, confirm, cancel));
        box.addEventListener('cancel', function (event) { event.preventDefault(); finish(false); });
        box.addEventListener('keydown', function (event) {
          if (event.key === 'Enter') { event.preventDefault(); if (event.target === cancel) finish(false); }
        });
        box.addEventListener('close', function () { finish(false); });
        state.confirm = { cancel: function () { finish(false); } };
        document.body.appendChild(box);
        box.showModal();
        cancel.focus();
      });
    }
    async function readOverview() {
      var sequence = ++state.readSeq;
      var data = await deps.api(base + 'overview');
      if (!alive() || sequence !== state.readSeq) return null;
      applyOverview(data);
      return state.data;
    }
    async function refresh() {
      if (locked() || !alive()) return;
      state.loading = true; state.error = ''; state.notice = '加载中…';
      render();
      try {
        if (await readOverview()) { state.notice = ''; state.needsRead = false; }
      } catch (error) {
        if (alive()) { state.error = '刷新账号配置失败：' + safeReason(error); state.notice = ''; }
      } finally {
        if (alive()) { state.loading = false; render(); }
      }
    }

    function receiptText(receipts) {
      var labels = { info: '信息获取', tracker: '网媒', music: '音乐', fan_groups: '粉丝群', live: '直播绑定', info_groups: '信息分组', tracker_groups: '网媒分组', music_groups: '音乐分组' };
      var statuses = { done: '已核验保存', noop: '无需变更', rejected: '已拒绝', unknown: '结果未知', not_attempted: '未执行' };
      return receipts.map(function (row) { return (labels[row.store] || '存储') + '：' + (statuses[row.status] || '结果未知'); }).join('；');
    }
    function plannedName(preview, payload, operation) {
      if (operation !== 'add') return null;
      var value = preview.name_resolution;
      if (!value || typeof value !== 'object' || Array.isArray(value) ||
          !same(Object.keys(value).sort(), ['name', 'reason', 'status']) ||
          typeof value.name !== 'string' || !value.name.trim() || value.name.length > 120 ||
          /[\x00-\x1f\x7f|\u0085\u2028\u2029]/.test(value.name) || typeof value.reason !== 'string') {
        throw new Error('新增账号名称计划无法核实');
      }
      var manual = typeof payload.name === 'string' && !!payload.name.trim();
      if (value.status === 'manual' && manual && value.name === payload.name && value.reason === '' ||
          value.status === 'resolved' && !manual && value.reason === '' ||
          value.status === 'fallback' && !manual && value.name === '未命名' &&
            ['unsupported', 'busy', 'unavailable', 'parse_changed', 'response_limited'].indexOf(value.reason) >= 0) return value;
      throw new Error('新增账号名称计划与输入不一致');
    }
    function plannedLive(preview, payload, operation) {
      if (operation !== 'live') return null;
      var value = preview.live_resolution;
      if (!value || typeof value !== 'object' || Array.isArray(value) ||
          !same(Object.keys(value).sort(), ['enabled', 'id', 'room']) ||
          value.id !== payload.id || typeof value.enabled !== 'boolean' || value.enabled !== payload.enabled ||
          typeof value.room !== 'string' || value.room.length > 128 ||
          value.room !== (payload.enabled ? payload.room : '')) {
        throw new Error('直播绑定计划与当前房间号或启用状态不一致');
      }
      return value;
    }
    function namingNotice(value) {
      if (!value || value.status === 'manual') return '';
      if (value.status === 'resolved') return '；默认名称「' + value.name + '」';
      var reasons = { unsupported: '此平台暂不支持获取公开名称', busy: '公开名称查询繁忙',
        unavailable: '公开名称查询未完成', parse_changed: '公开名称内容无法核实', response_limited: '公开名称超过查询预算' };
      return '；' + reasons[value.reason] + '，已按「未命名」保存';
    }
    async function mutate(endpoint, payload, options) {
      if (locked() || !alive()) return;
      cancelRoomParse();
      if (state.needsRead || !state.data) { state.error = '上次结果尚未核对，请先刷新，再决定下一步操作。'; render(); return; }
      options = options || {};
      var before = state.data.accounts.map(function (account) { return account.id; });
      var operation = endpoint === 'account-groups' ? 'groups' : endpoint.replace(/-/g, '_');
      var result, overview, succeeded = false;
      state.busy = true; state.error = ''; state.notice = operation === 'add' && !payload.name.trim() ? '正在获取公开名称并核验保存计划…' : '核验保存计划…'; state.receipts = [];
      render();
      try {
        var preview = await deps.post(base + 'plan', Object.assign({ operation: operation, revision: state.data.revision }, payload));
        if (!alive()) return;
        if (!preview || preview.ok !== true || preview.operation !== operation || typeof preview.plan !== 'string' || !preview.plan || preview.plan.length > 100 || preview.single_use !== true || preview.expires_in !== 180 || !Array.isArray(preview.stores) || preview.stores.some(function (store, index) { return typeof store !== 'string' || preview.stores.indexOf(store) !== index; })) {
          throw new Error(preview && preview.message || '保存计划无法核实');
        }
        var naming = plannedName(preview, payload, operation);
        var live = plannedLive(preview, payload, operation);
        if (options.confirm && !await ask(options.confirm.title, options.confirm.body + String.fromCharCode(10) + safeReason({ message: preview.summary }) + String.fromCharCode(10) + safeReason({ message: preview.warning }), options.confirm.action, true)) return;
        state.notice = '保存中…'; render();
        result = await deps.post(base + 'apply', { plan: preview.plan });
        if (!alive()) return;
        var receiptShape = result && Array.isArray(result.stores) && result.stores.every(function (row) { return row && typeof row.store === 'string' && typeof row.status === 'string'; });
        state.receipts = receiptShape ? result.stores : [];
        if (!result || result.ok !== true || result.operation !== operation || result.outcome !== 'complete' || !receiptShape || !same(preview.stores.slice().sort(), state.receipts.map(function (row) { return row.store; }).sort()) || state.receipts.some(function (row) { return ['done', 'noop'].indexOf(row.status) < 0 || row.verified !== true; })) {
          state.needsRead = true;
          state.error = '保存未完全核实，输入已保留。' + safeReason({ message: result && result.message }) + '。请先刷新并核对各项结果；不会自动重试。';
          return;
        }
        overview = await readOverview();
        if (!alive() || !overview) throw new Error('保存后列表未能核实');
        var verification = options.verify ? options.verify(overview) : '';
        if (!verification && live) {
          var bound = overview.accounts.filter(function (account) { return account.id === live.id; });
          if (bound.length !== 1 || bound[0].live_room !== live.room || (bound[0].modules.indexOf('live') >= 0) !== live.enabled) {
            verification = '直播绑定回读与保存目标不一致，输入已保留。请刷新核对后再决定下一步。';
          }
        }
        if (!verification && naming) {
          var added = overview.accounts.filter(function (account) { return before.indexOf(account.id) < 0; });
          if (added.length !== 1 || added[0].name !== naming.name) verification = '新增账号名称回读不一致，输入已保留。请刷新核对后再决定下一步。';
        }
        if (verification) { state.needsRead = true; state.error = verification; }
        else {
          if (options.after) options.after(overview, before);
          state.notice = (options.success || '已保存并回读核对') + namingNotice(naming);
          succeeded = true;
        }
      } catch (error) {
        if (!alive()) return;
        state.needsRead = true;
        state.error = (options.label || '保存') + '未能核实：' + safeReason(error) + '。输入已保留，请先刷新核对；不会自动重试。';
      } finally {
        if (alive()) {
          state.busy = false;
          if (!succeeded) state.notice = '';
          if (!succeeded && options.failure) options.failure();
          render();
        }
      }
    }
    function render() {
      cancelRoomParse(); state.roomUpdate = null;
      refreshButton.disabled = locked();
      closeButton.disabled = state.busy;
      closeButton.title = state.busy ? '保存进行中，完成后可关闭' : '';
      tabs.replaceChildren();
      moduleKeys.map(function (key) { return [key, moduleNames[key]]; }).concat([['groups', '分组']]).forEach(function (tab) {
        var tabButton = button(tab[1], function () { state.tab = tab[0]; state.error = ''; render(); }, '', state.busy);
        tabButton.id = 'ac-tab-' + tab[0];
        tabButton.setAttribute('role', 'tab');
        tabButton.setAttribute('aria-controls', 'ac-panel');
        tabButton.setAttribute('aria-selected', String(state.tab === tab[0]));
        tabButton.classList.toggle('active', state.tab === tab[0]);
        tabs.appendChild(tabButton);
      });
      body.setAttribute('aria-labelledby', 'ac-tab-' + state.tab);
      dialog.setAttribute('aria-busy', String(locked()));
      feedback.replaceChildren();
      feedback.classList.toggle('ac-feedback-error', !!state.error);
      if (state.receipts.length) feedback.appendChild(h('span', { class: 'ac-receipts', text: receiptText(state.receipts) }));
      if (state.error) {
        feedback.append(h('span', { text: state.error }), button('刷新核对', refresh, '', locked()));
      } else if (state.notice) feedback.appendChild(h('span', { text: state.notice }));
      if (!state.data) {
        body.replaceChildren(paragraph(state.loading ? '加载中…' : '账号配置尚未读取，请点击刷新重试。'));
      } else if (state.tab === 'groups') renderGroups();
      else renderAccounts();
      markDirty();
    }
    function renderAccounts() {
      var module = state.tab;
      var query = textInput('ac-search', state.query[module], function (value) { state.query[module] = value; state.page[module] = 1; renderAccountList(); }, { placeholder: '筛选名称、平台或分组' });
      query.setAttribute('aria-label', '筛选' + moduleNames[module]);
      var scope = h('select', { 'aria-label': '用途状态', value: state.scope[module], disabled: state.busy, onchange: function (event) {
        state.scope[module] = event.target.value; state.page[module] = 1; renderAccountList();
      } }, h('option', { value: 'all', text: '全部' }), h('option', { value: 'enabled', text: '已启用' }), h('option', { value: 'disabled', text: '未启用' }));
      scope.value = state.scope[module];
      var listHost = h('div', { class: 'ac-account-list', 'aria-label': moduleNames[module] + '列表' });
      var count = h('span', { class: 'small muted', 'aria-live': 'polite' });
      var pager = h('div', { class: 'ac-actions ac-pagination' });
      state.refs = { module: module, list: listHost, count: count, pager: pager };
      var left = h('section', { class: 'card ac-list-card', 'aria-label': moduleNames[module] },
        h('div', { class: 'ac-list-toolbar' }, query, scope),
        h('div', { class: 'ac-list-summary' }, count, module === 'live' ? null : button('新增账号', function () { state.adding[module] = true; render(); }, 'primary', locked())),
        listHost, pager);
      var detail = h('section', { class: 'ac-detail' });
      body.replaceChildren(h('div', { class: 'ac-layout' }, left, detail));
      renderAccountList();
      if (state.adding[module] && module !== 'live') renderAdd(detail, module);
      else {
        var selected = getAccount(state.selected[module]);
        if (selected) renderAccount(detail, selected, module);
        else detail.appendChild(h('div', { class: 'card' }, paragraph(module === 'live' ? '请先在信息获取或网媒账号中添加账号，再设置直播绑定。' : '该分类还没有账号，点击「新增账号」添加。')));
      }
    }
    function renderAccountList() {
      var refs = state.refs, module = state.tab;
      if (!refs.list || refs.module !== module || module === 'groups') return;
      var all = eligibleAccounts(module);
      var query = state.query[module].trim().toLocaleLowerCase();
      var rows = all.filter(function (account) {
        var enabled = account.modules.indexOf(module) >= 0;
        if (state.scope[module] === 'enabled' && !enabled || state.scope[module] === 'disabled' && enabled) return false;
        var haystack = [account.name, account.url, account.platform_name].concat(account.group_ids.map(function (gid) { return gid + ' ' + String(state.data.groups[gid] || ''); })).join(' ').toLocaleLowerCase();
        return !query || haystack.indexOf(query) >= 0;
      });
      refs.count.textContent = rows.length + ' / ' + all.length + ' 位账号';
      var listSequence = ++state.listSeq;
      refs.list.replaceChildren(); refs.pager.replaceChildren();
      var pages = Math.max(1, Math.ceil(rows.length / 200));
      state.page[module] = Math.min(Math.max(1, state.page[module]), pages);
      var currentPage = state.page[module];
      refs.pager.append(button('上一页', function () { state.page[module] -= 1; renderAccountList(); }, '', locked() || currentPage <= 1),
        h('span', { class: 'small muted', text: currentPage + ' / ' + pages + ' 页 · 每页 200 条' }),
        button('下一页', function () { state.page[module] += 1; renderAccountList(); }, '', locked() || currentPage >= pages));
      rows = rows.slice((currentPage - 1) * 200, currentPage * 200);
      if (!rows.length) {
        refs.list.appendChild(paragraph(all.length ? '当前筛选无结果，可清空筛选或切回「全部」。' : '该分类还没有账号，点击「新增账号」添加。'));
        return;
      }
      var offset = 0;
      function appendChunk() {
        if (!alive() || state.tab !== module || listSequence !== state.listSeq) return;
        rows.slice(offset, offset + 20).forEach(function (account) {
        var enabled = account.modules.indexOf(module) >= 0;
        var row = button('', function () { state.selected[module] = account.id; state.adding[module] = false; state.error = ''; render(); }, '', state.busy);
        row.className = 'ac-account-row';
        row.classList.toggle('selected', !state.adding[module] && state.selected[module] === account.id);
        row.setAttribute('aria-pressed', String(!state.adding[module] && state.selected[module] === account.id));
        row.dataset.accountId = account.id;
        row.append(h('span', { class: 'ac-row-head' }, h('strong', { class: 'ac-ellipsis', title: account.name || account.platform_name, text: account.name || account.platform_name || '未命名账号' }),
          h('span', { class: 'ac-badge', text: enabled ? '已启用' : '未启用' })),
          h('span', { class: 'small muted ac-ellipsis', title: account.url, text: account.platform_name + (account.group_ids.length ? ' · ' + account.group_ids.join('、') : ' · 未分组') }));
        refs.list.appendChild(row);
        });
        offset += 20;
        if (offset < rows.length) window.setTimeout(appendChunk, 0);
      }
      appendChunk();
    }
    function groupPicker(values, onChange, idPrefix) {
      var order = groupOrder();
      values.forEach(function (gid) { if (order.indexOf(gid) < 0) order.push(gid); });
      var box = h('div', { class: 'ac-group-picker' });
      var selection = paragraph(values.length ? '已选顺序：' + values.join(' → ') : '未分组');
      if (!order.length) box.appendChild(paragraph('还没有分组，可先保存账号，再到「分组」页签添加。'));
      order.forEach(function (gid, index) {
        var check = h('input', { id: idPrefix + '-' + index, type: 'checkbox', checked: values.indexOf(gid) >= 0, disabled: locked(),
          onchange: function (event) {
            var next = values.slice();
            if (event.target.checked && next.indexOf(gid) < 0) next.push(gid);
            if (!event.target.checked) next = next.filter(function (value) { return value !== gid; });
            values = next; onChange(next); markDirty();
            selection.textContent = next.length ? '已选顺序：' + next.join(' → ') : '未分组';
          } });
        box.appendChild(h('label', { class: 'ac-check', for: check.id }, check,
          h('span', { text: gid + ' · ' + String(state.data.groups[gid] || '未定义分组') })));
      });
      if (order.length) box.appendChild(selection);
      return box;
    }
    function validUrl(value, input) {
      try { var url = new URL(value); if (url.protocol === 'http:' || url.protocol === 'https:') return true; } catch (error) { /* Inline validation below. */ }
      input.setCustomValidity('请填写完整的 http 或 https 账号主页链接');
      input.reportValidity(); input.focus(); return false;
    }
    function renderAdd(host, module) {
      var draft = state.additions[module];
      var name = textInput('ac-add-name', draft.name, function (value) { draft.name = value; });
      var url = textInput('ac-add-url', draft.url, function (value) { draft.url = value; url.setCustomValidity(''); }, { maxlength: 2048, placeholder: 'https://…' });
      var form = h('form', { class: 'card ac-form', onsubmit: function (event) {
        event.preventDefault();
        if (!validUrl(draft.url.trim(), url)) return;
        var submitted = { name: draft.name.trim(), url: draft.url.trim(), modules: [module], group_ids: draft.group_ids.slice() };
        if (module === 'info') submitted.kind = draft.kind;
        mutate('add', submitted, { label: '新增账号', success: '账号已保存并回读核对', after: function (overview, before) {
          var added = overview.accounts.filter(function (account) { return before.indexOf(account.id) < 0; });
          if (added.length === 1) state.selected[module] = added[0].id;
          state.additions[module] = emptyAddition(); state.adding[module] = false;
        } });
      } }, h('h3', { class: 'card-title', text: '新增' + moduleNames[module] }),
        field('名称', name), paragraph('名称留空时尝试获取公开名称并附加平台标签；未取得时按「未命名」保存。手工名称保持原样。'), field('主页链接 *', url),
        paragraph('本次仅启用' + moduleNames[module] + '用途。'),
        module === 'info' ? kindPicker(draft.kind, function (value) { draft.kind = value; }) : null,
        h('div', { class: 'ac-field' }, h('span', { class: 'ac-field-label', text: '分组' }),
          groupPicker(draft.group_ids, function (values) { draft.group_ids = values; }, 'ac-add-group')),
        module === 'music' ? paragraph('音乐账号仅保存所选列表中的首个分组；按勾选先后确定首组。') : null,
        paragraph('* 为必填'),
        h('div', { class: 'ac-actions ac-actions-end' }, button('取消新增', async function () {
          if (additionDirty(draft) && !await ask('放弃新增', '新增账号还有未保存输入，取消后将放弃这些输入。', '放弃新增', true)) return;
          state.additions[module] = emptyAddition(); state.adding[module] = false; render();
        }, '', locked()), h('button', { class: 'btn primary', type: 'submit', disabled: locked(), text: '保存账号' })));
      host.appendChild(form);
      renderLookup(host, draft, url);
    }
    function renderAccount(host, account, module) {
      var draft = draftFor(account);
      var editable = account.profile_editable;
      var name = textInput('ac-edit-name', draft.name, function (value) { draft.name = value; }, { disabled: !editable });
      var url = textInput('ac-edit-url', draft.url, function (value) { draft.url = value; url.setCustomValidity(''); }, { disabled: !editable, maxlength: 2048 });
      var profile = h('form', { class: 'card ac-form', onsubmit: function (event) {
        event.preventDefault();
        if (!editable || !validUrl(draft.url.trim(), url)) return;
        var selectedModules = moduleKeys.filter(function (key) { return state.selected[key] === account.id; });
        mutate('update', { id: account.id, name: draft.name.trim(), url: draft.url.trim() }, {
          label: '保存名称链接', after: function (overview, before) {
            var updated = getAccount(account.id);
            if (!updated) {
              var added = overview.accounts.filter(function (item) { return before.indexOf(item.id) < 0; });
              if (added.length === 1) updated = added[0];
            }
            if (!updated) return;
            if (updated.id !== account.id) {
              delete state.drafts[account.id]; state.drafts[updated.id] = draft;
              selectedModules.forEach(function (key) { state.selected[key] = updated.id; });
            }
            draft.name = draft.originalName = updated.name; draft.url = draft.originalUrl = updated.url;
          }
        });
      } }, h('h3', { class: 'card-title', text: '名称与链接' }),
        field('名称', name), field('主页链接 *', url),
        paragraph(editable ? '保存会同步该账号的已有用途；直播录制设置保留。' : '该账号的身份存在冲突，名称与链接暂不可编辑。'),
        account.other_uses.length ? paragraph('其他用途（只读）：' + account.other_uses.join('、')) : null,
        h('div', { class: 'ac-actions ac-actions-end' }, button('撤销输入', function () {
          draft.name = draft.originalName = account.name; draft.url = draft.originalUrl = account.url; render();
        }, '', locked() || !editable), h('button', { class: 'btn primary', type: 'submit', disabled: locked() || !editable, text: '保存名称链接' })));
      var enabled = account.modules.indexOf(module) >= 0;
      var allowed = account.allowed_modules.indexOf(module) >= 0;
      var usage = h('div', { class: 'card ac-form' }, h('h3', { class: 'card-title', text: '用途' }),
        paragraph('当前' + moduleNames[module] + '：' + (enabled ? '已启用' : '未启用')),
        paragraph('取消单一用途将保留其他用途和已有历史，不执行全局删除。'),
        h('div', { class: 'ac-actions ac-actions-end' }, button(enabled ? '取消' + moduleNames[module] : '启用' + moduleNames[module], async function () {
          if (profileDirty(draft) || groupsDirty(draft) || extraDirty(draft)) {
            state.error = '该账号还有未保存输入，请先保存或撤销名称、链接和分组输入，再更改用途。'; render(); return;
          }
          mutate('module', { id: account.id, module: module, enabled: !enabled }, { label: '保存用途',
            success: enabled ? '已取消此用途并回读核对，其他用途和历史保留' : '已启用此用途并回读核对',
            confirm: enabled ? { title: '取消' + moduleNames[module], body: '取消「' + (account.name || account.platform_name) + '」的此项用途，其他用途与历史保留。', action: '取消此用途' } : null });
        }, enabled ? 'danger' : 'primary', locked() || (!enabled && !allowed))));
      var groupForm = h('form', { class: 'card ac-form', onsubmit: function (event) {
        event.preventDefault();
        mutate('account-groups', { id: account.id, group_ids: draft.group_ids.slice() }, { label: '保存账号分组', after: function () {
          var updated = getAccount(account.id);
          if (updated) { draft.group_ids = updated.group_ids.slice(); draft.originalGroups = updated.group_ids.slice(); }
        } });
      } }, h('h3', { class: 'card-title', text: '账号分组' }),
        groupPicker(draft.group_ids, function (values) { draft.group_ids = values; }, 'ac-edit-group'),
        paragraph('分组同步信息获取、网媒和音乐名单；音乐账号仅保存首个分组。按勾选先后确定首组。'),
        h('div', { class: 'ac-actions ac-actions-end' }, button('撤销输入', function () {
          draft.group_ids = account.group_ids.slice(); draft.originalGroups = account.group_ids.slice(); render();
        }, '', locked()), h('button', { class: 'btn primary', type: 'submit', disabled: locked(), text: '保存分组' })));
      var order = h('div', { class: 'card ac-form' }, h('h3', { class: 'card-title', text: '账号顺序' }),
        paragraph('顺序同步该账号所在的信息获取、网媒和音乐名单。'),
        h('div', { class: 'ac-actions ac-actions-end' },
          button('上移', function () { mutate('move', { id: account.id, delta: -1 }, { label: '上移账号' }); }, '', locked()),
          button('下移', function () { mutate('move', { id: account.id, delta: 1 }, { label: '下移账号' }); }, '', locked())));
      host.appendChild(profile);
      if (editable) renderLookup(host, draft, url);
      if (module === 'live') renderLive(host, account, draft);
      else host.appendChild(usage);
      if (module === 'info' && enabled) renderKind(host, account, draft);
      host.append(groupForm, order);
      host.appendChild(h('div', { class: 'card ac-form' }, h('h3', { class: 'card-title', text: '移除账号' }),
        paragraph('移除该账号的全部用途，已下载文件、采集历史与录制文件保留。'),
        h('div', { class: 'ac-actions ac-actions-end' }, button('移除全部用途', function () {
          mutate('remove', { id: account.id }, { label: '移除账号', confirm: { title: '移除账号全部用途',
            body: '账号：「' + (account.name || account.platform_name) + '」\n主页：' + account.url + '\n当前用途：' + account.modules.map(function (key) { return moduleNames[key] || key; }).join('、') + '\n已下载文件、采集历史与录制文件保留。', action: '移除全部用途' },
            after: function () { delete state.drafts[account.id]; } });
        }, 'danger', locked() || account.ambiguous))));
    }

    function kindPicker(value, onChange) {
      var control = h('select', { 'aria-label': '信息采集类型', disabled: locked(), onchange: function (event) { onChange(event.target.value); markDirty(); } },
        h('option', { value: '', text: '默认类型' }), h('option', { value: 'video', text: '仅视频' }),
        h('option', { value: 'dynamic', text: '仅动态' }), h('option', { value: 'all', text: '视频和动态' }));
      control.value = value; return control;
    }
    function renderKind(host, account, draft) {
      host.appendChild(h('form', { class: 'card ac-form', onsubmit: function (event) {
        event.preventDefault();
        mutate('kind', { id: account.id, kind: draft.kind }, { label: '保存采集类型', after: function () {
          var updated = getAccount(account.id); if (updated) draft.kind = draft.originalKind = updated.collection_kind;
        } });
      } }, h('h3', { class: 'card-title', text: '信息采集类型' }), kindPicker(draft.kind, function (value) { draft.kind = value; }),
      h('div', { class: 'ac-actions ac-actions-end' }, button('撤销类型输入', function () { draft.kind = draft.originalKind; render(); }, '', locked()),
        h('button', { class: 'btn primary', type: 'submit', text: '保存采集类型', disabled: locked() }))));
    }
    function roomResult(value, payload) {
      var reasons = { complete: ['room_id', 'room_link', 'account_link'],
        unrecognized: ['not_room_link'], unsupported: ['network_required', 'no_offline_mapping', 'platform_unsupported'],
        invalid: ['invalid_input', 'platform_mismatch', 'unknown_host'] };
      var source = payload.text.trim() ? 'input' : 'account';
      if (!value || typeof value !== 'object' || Array.isArray(value) ||
          !same(Object.keys(value).sort(), ['id', 'ok', 'reason', 'revision', 'room', 'source', 'status', 'version']) ||
          value.version !== 1 || typeof value.ok !== 'boolean' || value.id !== payload.id ||
          value.revision !== payload.revision || value.source !== source || typeof value.status !== 'string' ||
          !Object.prototype.hasOwnProperty.call(reasons, value.status) ||
          reasons[value.status].indexOf(value.reason) < 0 || value.ok !== (value.status === 'complete') ||
          typeof value.room !== 'string' || value.room.length > 128 ||
          /[\s\x00-\x1f\x7f|\u0085\u2028\u2029]/.test(value.room) ||
          (value.ok ? !value.room || value.room.indexOf('://') >= 0 ||
            (source === 'account' ? value.reason !== 'account_link' : value.reason === 'account_link') : value.room !== '')) {
        throw new Error('提取结果无法核实');
      }
      return value;
    }
    function roomFeedback(value) {
      var messages = { invalid_input: '房间内容格式无效，请填写纯房间号或一条完整直播间链接。',
        platform_mismatch: '直播间链接与所选账号平台不一致，请核对后重新提取。',
        unknown_host: '此链接地址无法核实，请填写对应平台的完整直播间链接。',
        not_room_link: '未从此链接识别到房间号，请填写直播间链接或手工房间号。',
        network_required: '此链接需要联网转换，当前不自动转换；请填写完整直播间链接或房间号。',
        no_offline_mapping: '此账号主页无法直接提取房间号，请填写直播间链接或手工房间号。',
        platform_unsupported: '此账号平台不支持直播绑定。' };
      return value.ok ? '已提取房间号「' + value.room + '」，仅填入草稿；请核对启用状态并保存。' : messages[value.reason];
    }
    function renderLive(host, account, draft) {
      var form, extract, save, status;
      var enabled = h('input', { id: 'ac-live-enabled', type: 'checkbox', checked: draft.liveEnabled, disabled: locked(), onchange: function (event) {
        cancelRoomParse(); draft.liveEnabled = event.target.checked; markDirty();
      } });
      var room = textInput('ac-live-room', draft.liveRoom, function (value) {
        draft.liveRoom = value; draft.roomMessage = ''; update();
      }, { maxlength: 2048, placeholder: '房间号或一条完整直播间链接' });
      function update() {
        if (extract) extract.disabled = locked() || !!state.roomPending || state.needsRead || state.data.capabilities.live_room_parse !== true;
        if (save) save.disabled = locked() || !!state.roomPending;
        if (status) status.textContent = draft.roomMessage || '粘贴完整直播间链接后可提取；留空提取会使用已保存的账号主页。提取不会保存或开启绑定。';
      }
      async function extractRoom() {
        if (locked() || state.roomPending || !alive()) return null;
        if (state.needsRead || state.data.capabilities.live_room_parse !== true) {
          draft.roomMessage = '当前账号配置尚不能核验提取，请刷新后重试；也可手工填写房间号。'; update(); return null;
        }
        var originalRoom = draft.liveRoom, originalEnabled = draft.liveEnabled;
        var payload = { id: account.id, revision: state.data.revision, text: originalRoom.trim() };
        var ticket = { sequence: ++state.roomSeq, draft: draft };
        state.roomPending = ticket;
        draft.roomMessage = payload.text ? '提取房间号中…' : '从已保存账号主页提取中…'; update();
        function current() { return alive() && !locked() && form.isConnected && state.tab === 'live' &&
          state.selected.live === account.id && state.roomPending === ticket && state.roomSeq === ticket.sequence &&
          state.data.revision === payload.revision && draft.liveRoom === originalRoom && draft.liveEnabled === originalEnabled; }
        try {
          var value = await deps.post(base + 'parse-room', payload);
          if (!current()) return null;
          value = roomResult(value, payload);
          draft.roomMessage = roomFeedback(value);
          if (!value.ok) return null;
          draft.liveRoom = value.room; room.value = value.room; markDirty();
          return value;
        } catch (error) {
          if (current()) draft.roomMessage = '提取房间号未能核实，原输入已保留；请刷新后重新提取或手工填写房间号。';
          return null;
        } finally {
          if (state.roomPending === ticket) { state.roomPending = null; update(); }
        }
      }
      form = h('form', { class: 'card ac-form', onsubmit: async function (event) {
        event.preventDefault();
        if (locked() || state.roomPending) return;
        if (state.needsRead) { state.error = '上次结果尚未核对，请先刷新，再决定下一步操作。'; render(); return; }
        var originalEnabled = draft.liveEnabled, revision = state.data.revision;
        if (draft.liveEnabled && draft.liveRoom.trim()) {
          var value = await extractRoom();
          if (!value || !alive() || !form.isConnected || state.tab !== 'live' || state.selected.live !== account.id ||
              state.data.revision !== revision || draft.liveEnabled !== originalEnabled || draft.liveRoom !== value.room) return;
        }
        mutate('live', { id: account.id, room: draft.liveEnabled ? draft.liveRoom.trim() : '', enabled: draft.liveEnabled }, { label: '保存直播绑定',
          confirm: !draft.liveEnabled && draft.originalLiveEnabled ? { title: '解除直播绑定', body: '解除「' + (account.name || account.platform_name) + '」的账号绑定；录制文件保留。', action: '解除绑定' } : null,
          after: function () { var updated = getAccount(account.id); if (updated) {
            draft.liveRoom = draft.originalLiveRoom = updated.live_room;
            draft.liveEnabled = draft.originalLiveEnabled = updated.modules.indexOf('live') >= 0;
            draft.roomMessage = '';
          } }
        });
      } }, h('h3', { class: 'card-title', text: '直播绑定' }), h('label', { class: 'ac-check', for: enabled.id }, enabled, h('span', { text: '启用账号直播绑定' })),
        field('房间号或直播间链接', room));
      extract = button('提取房间号', extractRoom, '', locked());
      status = paragraph(''); status.id = 'ac-live-room-status'; status.setAttribute('aria-live', 'polite');
      room.setAttribute('aria-describedby', status.id);
      save = h('button', { class: 'btn primary', type: 'submit', text: '保存直播绑定', disabled: locked() });
      form.append(h('div', { class: 'ac-actions' }, extract), status,
        paragraph('支持直接提取完整直播间长链接和快手主页；其它主页及短链接需手工填写。可解析的平台允许先留空，保存为待解析绑定。新绑定不会开启监控或录制；正在监控或录制的绑定会拒绝修改。'),
        h('div', { class: 'ac-actions ac-actions-end' }, button('撤销绑定输入', function () {
          cancelRoomParse(); draft.liveRoom = draft.originalLiveRoom; draft.liveEnabled = draft.originalLiveEnabled; draft.roomMessage = ''; render();
        }, '', locked()), save));
      state.roomUpdate = update; update(); host.appendChild(form);
    }
    function renderLookup(host, draft, urlInput) {
      var caps = state.data.capabilities;
      if (!caps.search && !caps.auto_name) return;
      var tab = state.tab, queryValue = '', platformValue = 'netease';
      var status = paragraph('公开查询只填入当前草稿，需要另行保存。');
      status.setAttribute('aria-live', 'polite');
      var results = h('div', { class: 'ac-lookup-results' });
      var card = h('div', { class: 'card ac-form' }, h('h3', { class: 'card-title', text: '公开账号查询' }));
      function current(sequence) { return alive() && !locked() && state.tab === tab && card.isConnected && sequence === state.lookupSeq; }
      if (caps.auto_name) card.appendChild(button('获取公开名称', async function (event) {
        if (locked() || !validUrl(draft.url.trim(), urlInput)) return;
        var sequence = ++state.lookupSeq, originalUrl = draft.url, originalName = draft.name;
        var trigger = event.currentTarget; trigger.disabled = true; status.textContent = '查询名称中…';
        try {
          var result = await deps.post(base + 'auto-name', { url: draft.url.trim() });
          if (!current(sequence) || draft.url !== originalUrl || draft.name !== originalName) return;
          if (!result || result.ok !== true || result.status !== 'complete' || typeof result.name !== 'string' || !result.name.trim() || result.name.length > 120 || /[\x00-\x1f\x7f|\u0085\u2028\u2029]/.test(result.name)) { status.textContent = safeReason({ message: result && result.message || '此平台暂不支持获取公开名称' }); return; }
          draft.name = result.name; render();
        } catch (error) { if (current(sequence)) status.textContent = '名称查询未完成：' + safeReason(error); }
        finally { if (trigger.isConnected) trigger.disabled = locked(); }
      }, '', locked()));
      if (caps.search) {
        var platform = h('select', { 'aria-label': '账号搜索平台', disabled: locked(), onchange: function (event) { platformValue = event.target.value; state.lookupSeq += 1; results.replaceChildren(); } },
          h('option', { value: 'netease', text: '网易云音乐' }), h('option', { value: 'qq', text: 'QQ 音乐' }));
        if (Array.isArray(caps.search_platforms) && caps.search_platforms.indexOf('kuwo') >= 0) {
          platform.appendChild(h('option', { value: 'kuwo', text: '酷我音乐（歌手候选）' }));
        }
        var query = textInput('ac-lookup-query', '', function (value) { queryValue = value; state.lookupSeq += 1; results.replaceChildren(); }, { placeholder: '搜索公开账号名称' });
        card.append(h('div', { class: 'ac-list-toolbar' }, query, platform), button('搜索公开账号', async function (event) {
          if (locked() || !queryValue.trim()) return;
          var sequence = ++state.lookupSeq, originalQuery = queryValue, originalPlatform = platformValue, originalUrl = draft.url, originalName = draft.name;
          var trigger = event.currentTarget; trigger.disabled = true; status.textContent = '搜索中…'; results.replaceChildren();
          try {
            var result = await deps.post(base + 'search', { query: queryValue.trim(), platform: platformValue });
            if (!current(sequence) || queryValue !== originalQuery || platformValue !== originalPlatform || draft.url !== originalUrl || draft.name !== originalName) return;
            if (!result || result.ok !== true || !Array.isArray(result.results) || result.results.length > 20) { status.textContent = safeReason({ message: result && result.message || '搜索结果无法核实' }); return; }
            if (originalPlatform === 'kuwo') {
              var seenSingers = {};
              if (result.status !== 'complete' || result.results.length > 10 || result.results.some(function (row) {
                if (!row || row.platform !== 'kuwo' || row.kind !== 'singer' || typeof row.name !== 'string' || !row.name.trim() || row.name.length > 120 || /[\x00-\x1f\x7f|\u0085\u2028\u2029]/.test(row.name) || typeof row.url !== 'string' || !/^https:\/\/www\.kuwo\.cn\/singer_detail\/[1-9][0-9]{0,19}$/.test(row.url) || seenSingers[row.url]) return true;
                seenSingers[row.url] = true; return false;
              })) { status.textContent = '歌手候选无法核实，请修改关键词后重试。'; return; }
              status.textContent = result.results.length ? '酷我歌曲匹配的歌手候选可能不完整；选择后填入草稿，不会自动保存。' : '没有歌曲匹配的歌手候选，可修改关键词后重试。';
            } else status.textContent = result.results.length ? '选择一个结果填入草稿；不会自动保存。' : '没有匹配账号，可修改关键词后重试。';
            result.results.forEach(function (row) {
              if (!row || typeof row.name !== 'string' || typeof row.url !== 'string' || row.name.length > 120 || row.url.length > 2048 || !/^https:\/\//.test(row.url)) return;
              results.appendChild(button(row.name + ' · ' + row.url, function () {
                if (!current(sequence) || queryValue !== originalQuery || platformValue !== originalPlatform || draft.url !== originalUrl || draft.name !== originalName) return;
                draft.name = row.name; draft.url = row.url; state.lookupSeq += 1; render();
              }, '', locked()));
            });
          } catch (error) { if (current(sequence)) status.textContent = '账号搜索未完成：' + safeReason(error); }
          finally { if (trigger.isConnected) trigger.disabled = locked(); }
        }, '', locked()), results);
      }
      card.appendChild(status); host.appendChild(card);
    }

    async function selectGroup(gid) {
      if (locked()) return;
      if (groupDirty() && !await ask('放弃分组输入', '当前分组还有未保存修改，切换后将放弃这些输入。', '放弃修改', true)) return;
      if (!alive()) return;
      var name = gid ? String(state.data.groups[gid] || '') : '';
      state.groupDraft = { gid: gid, name: name, originalGid: gid, originalName: name };
      render();
    }
    function renderGroups() {
      state.refs = {};
      var order = groupOrder(), draft = state.groupDraft;
      var listHost = h('div', { class: 'ac-account-list', 'aria-label': '分组列表' });
      order.forEach(function (gid) {
        var row = button('', function () { selectGroup(gid); }, '', state.busy);
        row.className = 'ac-account-row';
        row.classList.toggle('selected', draft.originalGid === gid);
        row.setAttribute('aria-pressed', String(draft.originalGid === gid));
        row.dataset.groupId = gid;
        row.append(h('strong', { class: 'ac-ellipsis', title: String(state.data.groups[gid]), text: gid + ' · ' + String(state.data.groups[gid]) }));
        listHost.appendChild(row);
      });
      if (!order.length) listHost.appendChild(paragraph('还没有分组，请在右侧填写编号和名称后保存。'));
      var left = h('section', { class: 'card ac-list-card' },
        h('div', { class: 'ac-list-summary' }, h('span', { class: 'small muted', text: order.length + ' 个分组' }), button('新增分组', function () { selectGroup(''); }, '', locked())), listHost);
      var gidInput = textInput('ac-group-id', draft.gid, function (value) { draft.gid = value; }, { disabled: !!draft.originalGid, maxlength: 2 });
      var nameInput = textInput('ac-group-name', draft.name, function (value) { draft.name = value; });
      var form = h('form', { class: 'card ac-form', onsubmit: function (event) {
        event.preventDefault();
        var gid = draft.gid.trim(), name = draft.name.trim();
        if (!/^(\d)\1$/.test(gid) || !name) {
          var input = !/^(\d)\1$/.test(gid) ? gidInput : nameInput; input.setCustomValidity('编号须为 00、11 至 99 之一，并填写分组名称'); input.reportValidity(); input.focus();
          input.addEventListener('input', function () { input.setCustomValidity(''); }, { once: true }); return;
        }
        mutate('group-save', { gid: gid, name: name }, { label: '保存分组', verify: function (overview) {
          return String(overview.groups[gid] || '') === name ? '' : '分组回读结果与保存目标不一致，输入已保留。请核对各名单后重试。';
        }, after: function () { state.groupDraft = { gid: gid, name: name, originalGid: gid, originalName: name }; } });
      } }, h('h3', { class: 'card-title', text: draft.originalGid ? '编辑分组' : '新增分组' }),
        field('编号 *', gidInput), field('名称 *', nameInput),
        paragraph('同编号保存即改名。分组定义与顺序同步信息获取、网媒和音乐名单。'),
        paragraph('* 为必填'), h('div', { class: 'ac-actions ac-actions-end' },
          button('撤销输入', function () { draft.gid = draft.originalGid; draft.name = draft.originalName; render(); }, '', locked()),
          h('button', { class: 'btn primary', type: 'submit', disabled: locked(), text: '保存分组' })));
      var detail = h('section', { class: 'ac-detail' }, form);
      if (draft.originalGid) {
        var groupIndex = order.indexOf(draft.originalGid);
        detail.appendChild(h('div', { class: 'card ac-form' }, h('h3', { class: 'card-title', text: '分组操作' }),
          paragraph('删除分组会同步解绑三个功能中的该分组，账号仍保留。'),
          h('div', { class: 'ac-actions ac-group-actions' }, button('删除分组', async function () {
            var gid = draft.originalGid;
            var retainedDraft = { gid: draft.gid, name: draft.name, originalGid: draft.originalGid, originalName: draft.originalName };
            mutate('group-delete', { gid: gid }, { label: '删除分组', confirm: { title: '删除分组', body: '删除「' + gid + ' · ' + draft.originalName + '」，同步解绑信息获取、网媒和音乐名单中的该分组，账号保留。', action: '删除分组' }, verify: function (overview) {
              return Object.prototype.hasOwnProperty.call(overview.groups, gid) || overview.accounts.some(function (account) { return account.group_ids.indexOf(gid) >= 0; })
                ? '分组尚未完全删除或解绑，请核对各名单后重试。' : '';
            }, after: function () { state.groupDraft = { gid: '', name: '', originalGid: '', originalName: '' }; },
              failure: function () { state.groupDraft = retainedDraft; } });
          }, 'danger', locked()), h('span', { class: 'ac-flex-space' }),
          button('上移', function () { mutate('group-move', { gid: draft.originalGid, delta: -1 }, { label: '上移分组' }); }, '', locked() || groupIndex <= 0),
          button('下移', function () { mutate('group-move', { gid: draft.originalGid, delta: 1 }, { label: '下移分组' }); }, '', locked() || groupIndex < 0 || groupIndex >= order.length - 1))));
      }
      body.replaceChildren(h('div', { class: 'ac-layout' }, left, detail));
    }
    return instance;
  }
}());
