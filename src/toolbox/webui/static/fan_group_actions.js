(function () {
  'use strict';
  window.FanGroupActions = {
    mount: function (root, ctx) {
      var h = ctx.h, saved = ctx.state, current = ctx.current;
      var post = ctx.post, controls = [], callbacks = ctx.callbacks, initialized = false;
      var mode = h('select', { class: 'select', 'aria-label': 'QQ群批量来源' },
        h('option', { value: 'custom' }, '自定义多行导入'), h('option', { value: 'catalog' }, '按群号订阅官方目录'));
      mode.value = saved.batchMode || 'custom';
      var input = h('textarea', { class: 'textarea', rows: 4, 'aria-label': 'QQ群批量内容',
        placeholder: '每行一条完整群资料分享链接（免登录）或群号（需登录），每批最多 100 条', style: 'width:100%;min-width:0;resize:vertical' });
      input.autocomplete = 'off';
      var preview = h('button', { class: 'btn primary', type: 'button' }, '预览批量订阅');
      var status = h('div', { class: 'small', role: 'status', style: 'margin-top:8px;overflow-wrap:anywhere' });
      var jobs = h('div', { style: 'margin-top:8px' }), receipts = h('div', { style: 'margin-top:8px;min-width:0' });
      var card = h('div', { class: 'card', style: 'margin-bottom:12px;min-width:0' },
        h('div', { class: 'row-title' }, 'QQ群批量导入与订阅'),
        h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' }, mode, preview), input,
        h('div', { class: 'muted small', style: 'margin-top:6px' }, '每个群需各自一条完整资料分享链接，分享链接免登录、群号需登录；已有分享链接不会被目录群号覆盖。取消保留已完成记录。'), status, jobs, receipts);
      root.appendChild(card);
      function busy() { return !!saved.activity; }
      function signature() { return JSON.stringify({ mode: mode.value, text: mode.value === 'custom' ? input.value : '' }); }
      function sync() {
        if (!current()) { if (saved.actionView && saved.actionView.sync !== sync) saved.actionView.sync(); return; }
        mode.disabled = busy(); input.disabled = busy() || mode.value !== 'custom';
        input.style.display = mode.value === 'custom' ? '' : 'none'; preview.disabled = busy();
        controls.forEach(function (entry) { entry.control.disabled = busy() || !!(entry.disabled && entry.disabled()); });
        root.querySelectorAll('[data-fg-action]').forEach(function (button) { button.disabled = busy(); });
        if (saved.error) status.textContent = saved.error;
      }
      function renderReceipt(job, kind) {
        receipts.replaceChildren(); if (!job) return;
        var result = job.result || {}, labels = { completed: '已完成并核对', skipped: '已跳过', partial: '部分保存',
          failed: '失败', uncertain: '结果未核实', cancelled: '已取消' };
        receipts.appendChild(h('div', { class: 'row-title' }, kind === 'public' ? '本次平台查询回执' : '本次QQ群操作回执'));
        receipts.appendChild(h('div', { class: 'small', style: 'margin-top:8px;overflow-wrap:anywhere' }, result.summary || job.error || '未取得完整完成信息'));
        if (kind !== 'public' && result.total !== undefined) receipts.appendChild(h('div', { class: 'small', style: 'margin-top:6px;overflow-wrap:anywhere' },
          '成功 ' + Number(result.ok || 0) + ' / ' + Number(result.total || 0) + ' · 失败 ' + Number(result.failed || (result.errors || []).length || 0)
          + ' · 跳过 ' + Number(result.skipped || 0) + ' · 未执行 ' + Number(result.unprocessed || 0)));
        (result.receipts || []).forEach(function (row) {
          var item = h('div', { class: 'card', style: 'margin-top:8px;padding:10px;min-width:0;overflow-wrap:anywhere' },
            h('div', { class: 'small' }, (row.name || 'QQ群') + ' · ' + row.no + ' · ' + (labels[row.state] || '待核对')),
            h('div', { class: 'muted small', style: 'margin-top:5px' }, '历史：' + (row.history_saved ? '已保存' : '未确认')
              + ' · 订阅：' + (row.subscribed ? '已保存' : '未确认') + ' · 写后核对：' + (row.verified ? '通过' : '未确认')));
          if (row.error) item.appendChild(h('div', { class: 'error small', style: 'margin-top:5px' }, row.error));
          (row.recovery || []).forEach(function (name) { item.appendChild(h('div', { class: 'small', style: 'margin-top:5px' }, '恢复备份：' + name)); });
          receipts.appendChild(item);
        });
        (result.errors || []).forEach(function (row) { receipts.appendChild(h('div', { class: 'error small', style: 'margin-top:6px;overflow-wrap:anywhere' }, (row.name || '') + ' · ' + (row.error || '未完成'))); });
        if (result.partial || result.cancelled || job.status === 'error') receipts.appendChild(h('div', { class: 'small', style: 'margin-top:8px' },
          '已完成的记录与恢复备份保留。请核对历史、订阅及逐项结果；不会自动回滚、重试或刷新。'));
      }
      function settled(job, kind) {
        if (!current()) {
          if (saved.actionView && saved.actionView.settled !== settled) saved.actionView.settled(job, kind);
          return;
        }
        renderReceipt(job, kind); status.textContent = '任务已返回，请核对回执；可刷新列表查看当前状态。'; sync();
        if (callbacks[kind]) callbacks[kind](job);
      }
      saved.actionView = { sync: sync, settled: settled, attach: attach };
      function attach(op) {
        if (!current()) { if (saved.actionView && saved.actionView.attach !== attach) saved.actionView.attach(op); return; }
        if (saved.activity !== op || !op.job) return;
        var jobHost = (op.kind === 'profile' || op.kind === 'edit') && root.querySelector('.fg-profile-job');
        ctx.watchJob(jobHost || jobs, op.job, null, { cancelable: true, clearPollErrorOnSuccess: true,
          preserveCancelledProgress: true, preserveErrorProgress: true,
          onPollError: function () {
            if (!current() || saved.activity !== op) return;
            (jobHost || status).replaceChildren('任务状态读取失败；操作不会重新提交。', h('button', { class: 'btn mini', type: 'button',
              onclick: function () { if (current() && saved.activity === op) { status.textContent = '正在读取同一任务…'; attach(op); } } }, '重新读取群任务'));
          },
          onSettled: function (job) {
            if (saved.activity !== op) return;
            saved.lastActionJob = job; saved.lastActionKind = op.kind; saved.activity = null;
            if (op.kind === 'public' && job.result) saved.publicResult = job.result;
            settled(job, op.kind);
          } });
      }
      function submit(op, url, payload) {
        op.phase = 'submitting'; status.textContent = '正在提交任务；不会自动重发。';
        return post(url, payload).then(function (result) {
          if (!result || !result.job) throw new Error('未取得任务标识，请先核对状态，勿直接重试。');
          op.job = result.job; op.phase = 'running'; attach(op);
        });
      }
      function failure(op, error) {
        if (saved.activity !== op) return;
        saved.error = (op.phase === 'submitting' ? '提交结果未核实，请先刷新核对，勿直接重试。' : '') + error.message;
        saved.activity = null; sync();
        if (callbacks.failure) callbacks.failure(op.kind, saved.error);
      }
      function run(kind, url, payload) {
        if (!current() || busy()) return;
        var op = { kind: kind, phase: 'submitting', job: '' }; saved.error = ''; saved.activity = op; sync();
        submit(op, url, payload).catch(function (error) { failure(op, error); });
      }
      function confirm(plan) {
        return new Promise(function (resolve) {
          var overlay = h('div', { class: 'preview-overlay', role: 'dialog', 'aria-modal': 'true', 'aria-label': '确认QQ群批量订阅' });
          var body = h('div', { style: 'padding:12px;overflow:auto;min-height:0;overflow-wrap:anywhere' },
            h('div', null, '将在服务器逐条查询并订阅 ' + plan.total + ' 条记录。'), h('div', { class: 'small', style: 'margin-top:8px' }, plan.note || ''));
          var actions = { subscribe: '新增订阅', update: '更新订阅', skip: '跳过重复 / 保留已有分享' };
          (plan.items || []).forEach(function (row) { body.appendChild(h('div', { class: 'small', style: 'margin-top:8px' },
            row.index + '. ' + (row.name || 'QQ群') + ' · ' + row.no + ' · ' + (actions[row.action] || '未知，需重新预览') + ' · ' + (row.source === 'share' ? '分享链接（免登录）' : '群号（需登录）'))); });
          var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
          var accept = h('button', { class: 'btn primary', type: 'button' }, '确认批量订阅');
          var closed = false, observer;
          function close(accepted) { if (closed) return; closed = true; if (observer) observer.disconnect(); overlay.remove(); if (current()) preview.focus(); resolve(accepted); }
          cancel.onclick = function () { close(false); }; accept.onclick = function () { close(current()); };
          overlay.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' || event.key === 'Enter') { event.preventDefault(); event.stopPropagation(); if (event.key === 'Escape') close(false); }
            if (event.key === 'Tab') { event.preventDefault(); (document.activeElement === cancel ? accept : cancel).focus(); }
          });
          overlay.appendChild(h('div', { class: 'preview-box', style: 'width:650px;max-width:100%;min-width:0' },
            h('div', { class: 'preview-caption' }, '确认QQ群批量订阅'), body,
            h('div', { class: 'toolbar', style: 'padding:12px;justify-content:flex-end;flex-wrap:wrap' }, cancel, accept)));
          root.appendChild(overlay); cancel.focus(); observer = new MutationObserver(function () { if (!current() || !overlay.isConnected) close(false); }); observer.observe(root, { childList: true });
        });
      }
      function startPreview(nextMode, text) {
        if (!current() || busy()) return;
        if (nextMode) { mode.value = nextMode; input.value = text || ''; }
        saved.batchMode = mode.value;
        var request = mode.value === 'custom' ? { mode: 'custom', text: input.value } : { mode: 'catalog' };
        var captured = signature(), op = { kind: 'batch', phase: 'preview', job: '' }; saved.activity = op; saved.error = ''; sync();
        status.textContent = '正在核对完整订阅范围…';
        post('/api/fangroups/qq/batch-preview', request).then(function (plan) {
          if (!current() || saved.activity !== op || signature() !== captured) return;
          if (!plan || !/^[a-f0-9]{64}$/.test(plan.plan_id || '') || !Array.isArray(plan.items)) throw new Error('未取得有效订阅计划，请重新预览');
          var expires = Date.now() + Number(plan.expires_in || 0) * 1000;
          return confirm(plan).then(function (accepted) {
            if (!accepted || !current() || saved.activity !== op) return;
            if (signature() !== captured) throw new Error('批量输入已变化，请重新预览');
            if (Date.now() >= expires) throw new Error('批量订阅计划已过期，请重新预览');
            return submit(op, '/api/fangroups/qq/batch', { plan_id: plan.plan_id, confirmed: true });
          });
        }).catch(function (error) { failure(op, error); }).finally(function () {
          if (saved.activity === op && !op.job) { saved.activity = null; if (current()) status.textContent = '本次订阅计划未提交。'; } sync();
        });
      }
      mode.addEventListener('change', function () { saved.batchMode = mode.value; sync(); });
      preview.addEventListener('click', function () { startPreview(); });
      return { busy: busy, sync: sync, run: run, preview: startPreview,
        request: function (kind, url, payload) {
          if (!current() || busy()) return;
          var op = { kind: kind, phase: 'submitting', job: '' }; saved.error = ''; saved.activity = op; sync();
          status.textContent = '正在提交操作；不会自动重发。';
          post(url, payload).then(function (result) {
            if (saved.activity !== op) return;
            var job = { status: 'done', result: Object.assign({}, result, { request_no: payload.no }) };
            saved.lastActionJob = job; saved.lastActionKind = kind; saved.activity = null; settled(job, kind);
          }).catch(function (error) { failure(op, error); });
        },
        register: function (control, disabled) { controls.push({ control: control, disabled: disabled }); if (initialized) sync(); },
        activate: function () { initialized = true; renderReceipt(saved.lastActionJob, saved.lastActionKind); sync(); if (saved.activity && saved.activity.job) attach(saved.activity); },
        download: function (url, payload, filename) {
          if (!current() || busy()) return;
          var op = { kind: 'download', phase: 'download', job: '' }; saved.activity = op; saved.error = ''; sync();
          ctx.downloadPost(url, payload, filename).then(function () { if (current()) status.textContent = 'Excel 已生成并交给浏览器下载。'; })
            .catch(function (error) { saved.error = 'Excel 下载未完成：' + error.message; })
            .finally(function () { if (saved.activity === op) saved.activity = null; sync(); });
        } };
    }
  };
}());
