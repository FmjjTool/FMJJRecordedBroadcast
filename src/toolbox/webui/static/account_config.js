(function () {
  'use strict';

  var activeWindow = null;
  var base = '/api/account-config/';
  var moduleNames = { tracker: '网媒账号', music: '音乐账号' };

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
      selected: { tracker: '', music: '' }, query: { tracker: '', music: '' },
      scope: { tracker: 'all', music: 'all' }, adding: { tracker: false, music: false },
      additions: { tracker: emptyAddition(), music: emptyAddition() }, drafts: {},
      groupDraft: { gid: '', name: '', originalGid: '', originalName: '' },
      refs: {}, confirm: null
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

    function emptyAddition() { return { name: '', url: '', group_ids: [] }; }
    function locked() { return state.busy || state.loading; }
    function alive() { return activeWindow === instance && dialog.isConnected && dialog.open; }
    function list(value) { return Array.isArray(value) ? value.map(String) : []; }
    function same(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
    function profileDirty(draft) { return draft.name !== draft.originalName || draft.url !== draft.originalUrl; }
    function groupsDirty(draft) { return !same(draft.group_ids, draft.originalGroups); }
    function additionDirty(draft) { return !!(draft.name || draft.url || draft.group_ids.length); }
    function groupDirty() {
      var draft = state.groupDraft;
      return draft.gid !== draft.originalGid || draft.name !== draft.originalName;
    }
    function hasDirty() {
      return additionDirty(state.additions.tracker) || additionDirty(state.additions.music) || groupDirty() ||
        Object.keys(state.drafts).some(function (id) { return profileDirty(state.drafts[id]) || groupsDirty(state.drafts[id]); });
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
        oninput: function (event) { onInput(event.target.value); markDirty(); } });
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
          originalName: account.name, originalUrl: account.url, originalGroups: account.group_ids.slice() };
      }
      return state.drafts[account.id];
    }
    function applyOverview(raw) {
      if (!raw || !Array.isArray(raw.accounts) || !raw.groups || typeof raw.groups !== 'object' || Array.isArray(raw.groups)) {
        throw new Error('账号列表内容不完整，请刷新重试');
      }
      state.data = { accounts: raw.accounts.map(function (account) {
        return { id: String(account.id || ''), name: String(account.name || ''), url: String(account.url || ''),
          platform: String(account.platform || ''), platform_name: String(account.platform_name || account.platform || ''),
          modules: list(account.modules), allowed_modules: list(account.allowed_modules), other_uses: list(account.other_uses),
          group_ids: list(account.group_ids), profile_editable: account.profile_editable === true };
      }), groups: raw.groups, group_order: list(raw.group_order) };
      state.data.accounts.forEach(function (account) {
        var draft = state.drafts[account.id];
        if (!draft) return;
        if (!profileDirty(draft)) {
          draft.name = draft.originalName = account.name;
          draft.url = draft.originalUrl = account.url;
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
      ['tracker', 'music'].forEach(function (module) {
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
      state.readSeq += 1;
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
    async function mutate(endpoint, payload, options) {
      if (locked() || !alive()) return;
      if (state.needsRead) { state.error = '上次保存结果尚未核对，请先刷新，再决定是否重试。'; render(); return; }
      options = options || {};
      var before = state.data ? state.data.accounts.map(function (account) { return account.id; }) : [];
      var result = null, writeError = null, readError = null, overview = null, succeeded = false;
      state.busy = true; state.error = ''; state.notice = '保存中…';
      render();
      try { result = await deps.post(base + endpoint, payload); } catch (error) { writeError = error; }
      try { overview = await readOverview(); } catch (error) { readError = error; }
      if (!alive()) return;
      state.busy = false; state.notice = '';
      if (readError || !overview) {
        state.needsRead = true;
        state.error = '保存后回读失败，输入已保留。请先刷新核对实际结果，再决定是否重试。' + (readError ? ' ' + safeReason(readError) : '');
      } else if (writeError || !result || result.ok !== true) {
        state.error = (options.label || '保存') + '失败：' + safeReason(writeError || { message: result && result.message }) + '。输入已保留，可核对后重试。';
      } else {
        var verification = options.verify ? options.verify(overview) : '';
        if (verification) state.error = verification;
        else {
          if (options.after) options.after(overview, before);
          state.notice = options.success || '已保存并回读核对';
          succeeded = true;
        }
      }
      if (!succeeded && options.failure) options.failure();
      render();
    }
    function render() {
      refreshButton.disabled = locked();
      closeButton.disabled = state.busy;
      closeButton.title = state.busy ? '保存进行中，完成后可关闭' : '';
      tabs.replaceChildren();
      [['tracker', '网媒账号'], ['music', '音乐账号'], ['groups', '分组']].forEach(function (tab) {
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
      var query = textInput('ac-search', state.query[module], function (value) { state.query[module] = value; renderAccountList(); }, { placeholder: '筛选名称、平台或分组' });
      query.setAttribute('aria-label', '筛选' + moduleNames[module]);
      var scope = h('select', { 'aria-label': '用途状态', value: state.scope[module], disabled: state.busy, onchange: function (event) {
        state.scope[module] = event.target.value; renderAccountList();
      } }, h('option', { value: 'all', text: '全部' }), h('option', { value: 'enabled', text: '已启用' }), h('option', { value: 'disabled', text: '未启用' }));
      scope.value = state.scope[module];
      var listHost = h('div', { class: 'ac-account-list', 'aria-label': moduleNames[module] + '列表' });
      var count = h('span', { class: 'small muted', 'aria-live': 'polite' });
      state.refs = { module: module, list: listHost, count: count };
      var left = h('section', { class: 'card ac-list-card', 'aria-label': moduleNames[module] },
        h('div', { class: 'ac-list-toolbar' }, query, scope),
        h('div', { class: 'ac-list-summary' }, count, button('新增账号', function () { state.adding[module] = true; render(); }, 'primary', locked())),
        listHost);
      var detail = h('section', { class: 'ac-detail' });
      body.replaceChildren(h('div', { class: 'ac-layout' }, left, detail));
      renderAccountList();
      if (state.adding[module]) renderAdd(detail, module);
      else {
        var selected = getAccount(state.selected[module]);
        if (selected) renderAccount(detail, selected, module);
        else detail.appendChild(h('div', { class: 'card' }, paragraph('该分类还没有账号，点击「新增账号」添加。')));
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
      refs.list.replaceChildren();
      if (!rows.length) {
        refs.list.appendChild(paragraph(all.length ? '当前筛选无结果，可清空筛选或切回「全部」。' : '该分类还没有账号，点击「新增账号」添加。'));
        return;
      }
      rows.forEach(function (account) {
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
        mutate('add', submitted, { label: '新增账号', success: '账号已保存并回读核对', after: function (overview, before) {
          var added = overview.accounts.filter(function (account) { return before.indexOf(account.id) < 0; });
          if (added.length === 1) state.selected[module] = added[0].id;
          state.additions[module] = emptyAddition(); state.adding[module] = false;
        } });
      } }, h('h3', { class: 'card-title', text: '新增' + moduleNames[module] }),
        field('名称', name), paragraph('名称可留空；此处不会自动获取昵称。'), field('主页链接 *', url),
        paragraph('本次仅启用' + moduleNames[module] + '用途。'),
        h('div', { class: 'ac-field' }, h('span', { class: 'ac-field-label', text: '分组' }),
          groupPicker(draft.group_ids, function (values) { draft.group_ids = values; }, 'ac-add-group')),
        module === 'music' ? paragraph('音乐账号仅保存所选列表中的首个分组；按勾选先后确定首组。') : null,
        paragraph('* 为必填'),
        h('div', { class: 'ac-actions ac-actions-end' }, button('取消新增', async function () {
          if (additionDirty(draft) && !await ask('放弃新增', '新增账号还有未保存输入，取消后将放弃这些输入。', '放弃新增', true)) return;
          state.additions[module] = emptyAddition(); state.adding[module] = false; render();
        }, '', locked()), h('button', { class: 'btn primary', type: 'submit', disabled: locked(), text: '保存账号' })));
      host.appendChild(form);
    }
    function renderAccount(host, account, module) {
      var draft = draftFor(account);
      var editable = account.profile_editable;
      var name = textInput('ac-edit-name', draft.name, function (value) { draft.name = value; }, { disabled: !editable });
      var url = textInput('ac-edit-url', draft.url, function (value) { draft.url = value; url.setCustomValidity(''); }, { disabled: !editable, maxlength: 2048 });
      var profile = h('form', { class: 'card ac-form', onsubmit: function (event) {
        event.preventDefault();
        if (!editable || !validUrl(draft.url.trim(), url)) return;
        var selectedModules = ['tracker', 'music'].filter(function (key) { return state.selected[key] === account.id; });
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
        paragraph(editable ? '名称与链接可能同步到该账号所在的信息获取名单。' : '该账号共享粉丝群或直播用途，名称与链接需在桌面统一编辑。'),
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
          if (profileDirty(draft) || groupsDirty(draft)) {
            state.error = '该账号还有未保存输入，请先保存或撤销名称、链接和分组输入，再更改用途。'; render(); return;
          }
          if (enabled && !await ask('取消' + moduleNames[module], '取消「' + (account.name || account.platform_name) + '」的' + moduleNames[module] + '用途？只取消此用途，其他用途和已有历史保留。', '取消此用途', true)) return;
          mutate('module', { id: account.id, module: module, enabled: !enabled }, { label: '保存用途',
            success: enabled ? '已取消此用途并回读核对，其他用途和历史保留' : '已启用此用途并回读核对' });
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
      host.append(profile, usage, groupForm, order);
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
      var gidInput = textInput('ac-group-id', draft.gid, function (value) { draft.gid = value; }, { disabled: !!draft.originalGid, maxlength: 32 });
      var nameInput = textInput('ac-group-name', draft.name, function (value) { draft.name = value; });
      var form = h('form', { class: 'card ac-form', onsubmit: function (event) {
        event.preventDefault();
        var gid = draft.gid.trim(), name = draft.name.trim();
        if (!gid || !name) {
          var input = !gid ? gidInput : nameInput; input.setCustomValidity('请填写分组编号和名称'); input.reportValidity(); input.focus();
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
            if (!await ask('删除分组', '删除「' + gid + ' · ' + draft.originalName + '」？将同步解绑信息获取、网媒和音乐名单中的该分组，账号保留。', '删除分组', true)) return;
            mutate('group-delete', { gid: gid }, { label: '删除分组', verify: function (overview) {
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
