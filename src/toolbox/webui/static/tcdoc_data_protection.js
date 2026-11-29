(function () {
  'use strict';

  var activeWindow = null;
  var endpoint = '/api/tcdoc/data-protection';

  window.openTcdocDataProtection = function (deps) {
    if (activeWindow && activeWindow.open) {
      activeWindow.focus();
      return activeWindow;
    }
    var h = deps.h;
    var data = null;
    var controls = {};
    var busy = false;
    var pendingAction = null;
    var previousFocus = document.activeElement;
    var dialog = h('dialog', { class: 'ac-dialog', id: 'tcdoc-data-protection',
      'aria-labelledby': 'tdp-title', tabindex: '-1',
      style: 'width:min(720px,calc(100vw - 32px));height:min(640px,calc(100dvh - 32px))' });
    var feedback = h('div', { class: 'ac-feedback', 'aria-live': 'polite' });
    var body = h('div', { class: 'ac-body' });
    var dirtyLabel = h('span', { class: 'ac-dirty small' });
    var reloadButton = button('重新读取', function () { requestAction('reload'); });
    var cancelButton = button('取消', function () { requestAction('close'); });
    var saveButton = button('保存', save, 'primary');
    var continueButton = button('继续编辑', dismissConfirmation);
    var discardButton = button('放弃修改', function () {
      var action = pendingAction;
      dismissConfirmation();
      if (action === 'reload') load();
      else close();
    }, 'danger');
    var confirmation = h('div', { class: 'ac-feedback hidden', role: 'alert' },
      h('span', { text: '还有未保存修改。放弃后无法恢复这些输入。' }),
      continueButton, discardButton);
    dialog.append(
      h('style', { text: '#tcdoc-data-protection .ac-field{grid-template-columns:130px minmax(0,1fr)}'
        + '@media(max-width:640px){#tcdoc-data-protection .ac-field{grid-template-columns:minmax(0,1fr)}}' }),
      h('div', { class: 'ac-header' }, h('h2', { id: 'tdp-title', class: 'ac-title', text: '数据防护' }),
        reloadButton),
      feedback, body, confirmation,
      h('div', { class: 'ac-footer' }, dirtyLabel,
        h('div', { class: 'ac-actions' }, cancelButton, saveButton))
    );
    activeWindow = dialog;
    document.body.appendChild(dialog);
    dialog.show();
    dialog.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        if (pendingAction) dismissConfirmation();
        else requestAction('close');
      }
      if (event.key === 'Enter' && event.target === discardButton) event.preventDefault();
      if (event.key === 'Enter' && !pendingAction
          && event.target.tagName !== 'TEXTAREA' && event.target.tagName !== 'BUTTON') {
        event.preventDefault();
        save();
      }
    });
    dialog.addEventListener('cancel', function (event) { event.preventDefault(); requestAction('close'); });
    dialog.addEventListener('close', dispose);
    window.addEventListener('beforeunload', beforeUnload);
    load();
    return dialog;

    function alive() { return dialog.isConnected && dialog.open && activeWindow === dialog; }
    function button(text, action, variant) {
      return h('button', { type: 'button', class: 'btn' + (variant ? ' ' + variant : ''),
        text: text, onclick: action });
    }
    function readRules() {
      var rules = {};
      if (!data) return rules;
      data.fields.forEach(function (field) {
        var control = controls[field.name];
        if (field.type === 'bool') rules[field.name] = control.checked;
        else if (field.type === 'int') rules[field.name] = Number(control.value);
        else rules[field.name] = control.value.split(/[\n,，]+/).map(function (value) { return value.trim(); })
          .filter(function (value) { return !!value; });
      });
      return rules;
    }
    function isDirty() {
      if (!data) return false;
      var rules = readRules();
      return data.fields.some(function (field) {
        return JSON.stringify(rules[field.name]) !== JSON.stringify(data.rules[field.name]);
      });
    }
    function updateState() {
      var dirty = isDirty();
      dirtyLabel.textContent = dirty ? '有未保存修改' : '';
      saveButton.disabled = busy || !data || !dirty;
      cancelButton.disabled = busy;
      reloadButton.disabled = busy;
      Object.keys(controls).forEach(function (name) { controls[name].disabled = busy; });
      dialog.setAttribute('aria-busy', String(busy));
    }
    function notice(text, error) {
      feedback.textContent = text;
      feedback.classList.toggle('ac-feedback-error', !!error);
    }
    function safeReason(error) {
      var message = error && error.message ? String(error.message) : '';
      if (!message || /cookie|token|authorization|traceback|[a-z]:[\/]|\\/i.test(message)) {
        return '数据防护服务暂不可用，请重新读取后重试';
      }
      return message.slice(0, 400);
    }
    function beforeUnload(event) {
      if (isDirty() || busy) { event.preventDefault(); event.returnValue = ''; }
    }
    function requestAction(action) {
      if (busy) return;
      if (!isDirty()) { if (action === 'reload') load(); else close(); return; }
      pendingAction = action;
      confirmation.classList.remove('hidden');
      continueButton.focus();
    }
    function dismissConfirmation() {
      pendingAction = null;
      confirmation.classList.add('hidden');
    }
    function close() { dialog.close(); }
    function dispose() {
      window.removeEventListener('beforeunload', beforeUnload);
      dialog.remove();
      if (activeWindow === dialog) activeWindow = null;
      if (previousFocus && previousFocus.isConnected) previousFocus.focus();
    }
    async function load() {
      if (busy) return;
      busy = true;
      notice('正在读取数据防护规则…');
      updateState();
      try {
        var result = await deps.api(endpoint);
        if (!alive()) return;
        if (!result || !Array.isArray(result.fields) || !result.rules || typeof result.revision !== 'string') {
          throw new Error('读取数据防护失败：规则内容不完整，请重新读取');
        }
        data = result;
        render();
        notice('');
      } catch (error) {
        if (alive()) notice('读取失败：' + safeReason(error), true);
      } finally {
        busy = false;
        if (alive()) updateState();
      }
    }
    function render() {
      controls = {};
      var form = h('div', { class: 'card ac-form' }, h('h3', { class: 'card-title', text: '可调整规则' }));
      data.fields.forEach(function (field) {
        var value = data.rules[field.name];
        var id = 'tdp-' + field.name;
        var control;
        if (field.type === 'bool') {
          control = h('input', { id: id, name: field.name, type: 'checkbox', checked: value === true });
        } else if (field.type === 'int') {
          control = h('input', { id: id, name: field.name, type: 'number', step: '1', required: true,
            min: field.min, max: field.max, value: value });
          control.addEventListener('wheel', function (event) { if (document.activeElement === control) control.blur(); }, { passive: true });
        } else {
          control = h('textarea', { id: id, name: field.name, class: 'textarea', rows: '2',
            style: 'min-height:64px;resize:vertical', value: Array.isArray(value) ? value.join('\n') : '',
            placeholder: '每行填写一个字段名，留空不额外要求' });
        }
        controls[field.name] = control;
        control.addEventListener('input', function () { dismissConfirmation(); updateState(); });
        control.addEventListener('change', updateState);
        var content = h('div', {}, control);
        if (field.suffix) content.appendChild(h('span', { class: 'small muted', text: field.suffix }));
        form.appendChild(h('div', { class: 'ac-field' }, h('label', { for: id, text: field.label }), content));
      });
      form.appendChild(h('p', { class: 'small muted ac-note',
        text: '新增记录核对全部必填项；修改记录仅拦截本次清空的必填项。保存后用于后续写入检查。' }));
      var locked = h('div', { class: 'card ac-form', style: 'margin-top:12px' },
        h('h3', { class: 'card-title', text: '固定保护规则' }));
      (data.locked_rules || []).forEach(function (rule) {
        locked.appendChild(h('p', { class: 'ac-note', text: rule }));
      });
      body.replaceChildren(form, locked);
    }
    async function save() {
      if (busy || !data || !isDirty()) return;
      var invalid = Object.keys(controls).map(function (key) { return controls[key]; })
        .find(function (control) { return !control.checkValidity(); });
      if (invalid) { invalid.reportValidity(); invalid.focus(); return; }
      busy = true;
      dismissConfirmation();
      notice('正在保存数据防护规则…');
      updateState();
      try {
        await deps.post(endpoint, { rules: readRules(), expected_revision: data.revision });
        if (!alive()) return;
        data = null;
        close();
        deps.toast('数据防护规则已保存', 'success');
      } catch (error) {
        if (alive()) notice('保存失败：' + safeReason(error), true);
      } finally {
        busy = false;
        if (alive()) updateState();
      }
    }
  };
}());
