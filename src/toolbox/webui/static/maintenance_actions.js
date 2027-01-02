(function () {
  'use strict';

  function confirmTargets(h, title, lines, action) {
    return new Promise(function (resolve) {
      var previous = document.activeElement;
      var overlay = h('div', { class: 'preview-overlay', role: 'dialog',
        'aria-modal': 'true', 'aria-label': title });
      var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
      var accept = h('button', { class: 'btn primary', type: 'button' }, action);
      var box = h('div', { class: 'preview-box', style: 'width:720px;max-width:100%;min-width:0' },
        h('div', { class: 'preview-caption' }, title),
        h('div', { style: 'padding:12px;overflow:auto;min-height:0;overflow-wrap:anywhere' },
          lines.map(function (line) { return h('p', null, line); })),
        h('div', { class: 'toolbar', style: 'padding:12px;justify-content:flex-end' }, cancel, accept));
      function close(value) {
        document.removeEventListener('keydown', key);
        overlay.remove();
        if (previous && previous.isConnected) previous.focus();
        resolve(value);
      }
      function key(event) {
        if (event.key === 'Escape') { event.preventDefault(); close(false); }
        if (event.key === 'Tab') {
          if (event.shiftKey && document.activeElement === cancel) { event.preventDefault(); accept.focus(); }
          else if (!event.shiftKey && document.activeElement === accept) { event.preventDefault(); cancel.focus(); }
        }
      }
      cancel.addEventListener('click', function () { close(false); });
      accept.addEventListener('click', function () { close(true); });
      overlay.addEventListener('click', function (event) { if (event.target === overlay) close(false); });
      overlay.appendChild(box); document.body.appendChild(overlay);
      document.addEventListener('keydown', key); cancel.focus();
    });
  }

  function runJob(host, helpers, url, payload, onResult, onSettled) {
    return helpers.post(url, payload).then(function (response) {
      if (!response || !response.job) throw new Error('未返回任务编号，请刷新核对执行状态');
      if (!host.isConnected) return;
      helpers.watchJob(host, response.job, function (job) {
        if (host.isConnected) onResult(job.result || {}, job);
      }, {
        cancelable: true, indeterminate: true, clearPollErrorOnSuccess: true,
        onSettled: function (job) {
          if (!host.isConnected) return;
          if (job.status !== 'done' && job.result) onResult(job.result, job);
          onSettled(job);
        },
        onPollError: function (_error, retry) {
          if (!host.isConnected || host.querySelector('[data-maintenance-poll]')) return;
          host.appendChild(helpers.h('button', { class: 'btn', type: 'button',
            'data-maintenance-poll': '1', onclick: function (event) {
              event.currentTarget.remove(); retry();
            } }, '重新读取任务状态'));
        }
      });
    });
  }

  function resultText(result, kind) {
    var completed = (result.complete === true || result.complete === 1) && result.status !== 'partial';
    if (kind === 'reports') {
      return (result.cancelled ? '已取消' : completed ? '已完成' : '部分完成')
        + ' · 成功 ' + (result.succeeded || 0) + ' / ' + (result.requested || 0)
        + ' 个文档 · 失败 ' + (result.failed || 0);
    }
    var text = (result.cancelled ? '已取消' : completed ? '已完成' : '部分完成')
      + ' · ' + (result.name || result.doc_key || '当前文档');
    if (kind === 'members') text += ' · ' + (result.records || 0) + ' 条记录 / '
      + (result.unique || 0) + ' 位成员 · 新增 ' + (result.added || 0);
    else if (kind === 'operation_log') text += ' · 操作记录 ' + (result.record_count || 0) + ' 条'
      + (result.time_min || result.time_max
        ? ' · ' + (result.time_min || '-') + ' ~ ' + (result.time_max || '-') : '');
    else text += ' · 修订 ' + (result.total || 0) + ' 条 · 新增 ' + (result.added || 0)
      + ' · 更新 ' + (result.updated || 0);
    if (result.complete === false || result.complete === 0) text += ' · 本次未完整抓取';
    return text;
  }

  function showReceipt(host, helpers, result, kind) {
    var h = helpers.h;
    var rows = kind === 'reports' ? (result.results || []) : [result];
    host.replaceChildren(h('div', { class: 'small', role: 'status' }, resultText(result, kind)));
    rows.forEach(function (row) {
      var artifacts = row.artifacts || (row.report ? { report: row.report } : {});
      var labels = { database: '数据库', json: 'JSON', excel: 'Excel', txt: '文本列表', report: '指标报表' };
      Object.keys(artifacts).forEach(function (key) {
        var item = artifacts[key] || {};
        host.appendChild(h('div', { class: 'muted small', style: 'overflow-wrap:anywhere' },
          (kind === 'reports' ? (row.name || row.doc_key) + ' · ' : '')
          + (labels[key] || key) + '：' + (item.saved ? '已保存'
            : item.skipped ? '已跳过' : '未保存') + (item.error ? ' · ' + item.error : '')));
      });
    });
  }

  function mountFetch(host, helpers, options) {
    var h = helpers.h, busy = false, blocked = false;
    var jobs = h('div'), receipt = h('div');
    var kind = options.kind;
    var normal = h('button', { class: 'btn', type: 'button' },
      kind === 'members' ? '抓取全部成员'
        : kind === 'operation_log' ? '抓取操作记录' : '抓取修订记录');
    var full = kind === 'revisions' ? h('button', { class: 'btn', type: 'button' }, '全量重拉') : null;
    var notice = h('span', { class: 'muted small', role: 'status' });
    var refresh = h('button', { class: 'btn', type: 'button', hidden: true }, '重新读取本地记录');
    host.append(h('div', { class: 'toolbar', style: 'margin-bottom:8px' }, normal, full, refresh, notice), receipt, jobs);
    function sync() { normal.disabled = busy || blocked || !options.docKey; if (full) full.disabled = normal.disabled; refresh.disabled = busy; }
    refresh.addEventListener('click', function () {
      if (busy) return;
      busy = true; sync();
      Promise.resolve(options.onRefreshed ? options.onRefreshed() : false).then(function (success) {
        if (!host.isConnected) return;
        if (success === false) throw new Error('本地记录未能读取，请重试读取并核对已有任务');
        notice.textContent = '本地记录已重新读取。提交状态仍不明时，请先核对现有任务与导出结果，确认任务结束后再重新进入本页。';
      }).catch(function (error) { if (host.isConnected) notice.textContent = '读取失败：' + error.message; })
        .then(function () { busy = false; sync(); });
    });
    function begin(all) {
      if (busy || blocked || !options.docKey) return;
      busy = true; sync();
      confirmTargets(h, kind === 'members' ? '抓取全部成员'
        : kind === 'operation_log' ? '抓取操作记录'
          : all ? '全量重拉修订' : '抓取修订记录', [
        (options.docName || options.docKey) + '（' + options.docKey + '）',
        kind === 'members' ? '读取该文档的云端数据并更新本地成员名单、JSON 和 Excel。'
          : kind === 'operation_log'
            ? '读取该文档的云端操作记录（只读）并更新本地 JSON 和文本列表。'
            : '读取该文档的云端数据并更新本地修订记录、JSON 和 Excel。',
        '取消在开始或落盘前检查，已保存的结果会保留；不会即时中止当前翻页请求。'
      ], '确认抓取').then(function (confirmed) {
        if (!confirmed || !host.isConnected) { busy = false; sync(); return; }
        notice.textContent = ''; receipt.replaceChildren();
        var payload = { doc_key: options.docKey, confirmed: true };
        if (kind === 'revisions') payload.full = !!all;
        runJob(jobs, helpers, '/api/tcdoc/' + kind + '/fetch', payload, function (result) {
          showReceipt(receipt, helpers, result, kind);
          if (options.onRefreshed) options.onRefreshed();
        }, function (job) {
          busy = false; sync();
          if (job.status === 'error') { blocked = true; refresh.hidden = false; sync(); notice.textContent = '抓取失败：' + (job.error || '请核对文档') + '；请重新读取本地记录并核对落盘结果。'; }
          else if (job.status === 'cancelled' && !job.result) notice.textContent = '已取消，已保存结果保留。';
        }).catch(function (error) {
          if (!host.isConnected) return;
          blocked = true; refresh.hidden = false; busy = false; sync(); notice.textContent = '提交未确认：' + error.message + '；请先刷新核对，勿重复提交。';
        });
      });
    }
    normal.addEventListener('click', function () { begin(false); });
    if (full) full.addEventListener('click', function () { begin(true); });
    sync();
  }

  function mountDocuments(host, helpers, options) {
    var h = helpers.h, docs = [], revision = '', busy = false, mustRefresh = true, generation = 0;
    var selected = options.selected || '', sort = { order: '', asc: true };
    var notice = h('div', { class: 'small', role: 'status' });
    var tableHost = h('div'), jobs = h('div'), receipt = h('div');
    var add = h('button', { class: 'btn', type: 'button' }, '添加文档');
    var edit = h('button', { class: 'btn', type: 'button' }, '编辑');
    var remove = h('button', { class: 'btn danger', type: 'button' }, '删除');
    var refresh = h('button', { class: 'btn', type: 'button' }, '刷新清单');
    var rebuild = h('button', { class: 'btn', type: 'button' }, '重建全部报表');
    host.replaceChildren(h('div', { class: 'toolbar', style: 'margin-bottom:8px' }, add, edit, remove, refresh, rebuild),
      notice, tableHost, receipt, jobs);
    function current() { return docs.find(function (doc) { return doc.key === selected; }); }
    function sync() {
      add.disabled = rebuild.disabled = busy || mustRefresh;
      edit.disabled = remove.disabled = busy || mustRefresh || !current();
      refresh.disabled = busy;
      if (!docs.length) rebuild.disabled = true;
    }
    function draw() {
      tableHost.replaceChildren();
      if (!docs.length) { tableHost.appendChild(h('div', { class: 'empty' }, '暂无文档，可添加文档。')); sync(); return; }
      var columns = [{ key: 'name', label: '名称' }, { key: 'kind', label: '类型' },
        { key: 'records', label: '记录数' }, { key: 'last', label: '最近采集' }, { key: 'url', label: '链接' }];
      var head = h('tr'), body = h('tbody');
      columns.forEach(function (column) {
        function changeSort() { helpers.cycleSort(sort, column.key); draw(); }
        head.appendChild(h('th', { class: 'sortable', title: column.label, tabindex: '0', style: 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap', 'aria-sort': sort.order === column.key ? sort.asc ? 'ascending' : 'descending' : 'none',
          onclick: changeSort, onkeydown: function (event) { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); changeSort(); } } }, column.label
          + (sort.order === column.key ? sort.asc ? ' ↑' : ' ↓' : '')));
      });
      helpers.sortRows(docs, columns, sort).forEach(function (doc) {
        var row = h('tr', { tabindex: '0', class: doc.key === selected ? 'selected' : '',
          'aria-selected': doc.key === selected ? 'true' : 'false', title: doc.name + ' · ' + doc.key });
        function choose() { if (busy) return; selected = doc.key; draw(); }
        row.addEventListener('click', choose);
        row.addEventListener('keydown', function (event) { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); choose(); } });
        row.addEventListener('dblclick', function () { choose(); if (!edit.disabled) openEditor(false); });
        row.append(h('td', { class: 'ellipsis', title: doc.name }, doc.name),
          h('td', { class: 'ellipsis', title: doc.kind_label || doc.kind || '' }, doc.kind_label || doc.kind || '-'),
          h('td', { class: 'num ellipsis', title: String(doc.records == null ? '-' : doc.records) }, doc.records == null ? '-' : helpers.fmtNumber(doc.records)),
          h('td', { class: 'ellipsis', title: doc.last ? helpers.fmtTime(doc.last) : '-' }, doc.last ? helpers.fmtTime(doc.last) : '-'),
          h('td', { class: 'ellipsis', title: doc.url }, doc.url ? h('a', { href: doc.url, target: '_blank', rel: 'noopener noreferrer' }, doc.url) : '-'));
        body.appendChild(row);
      });
      var table = h('table', { class: 'db-table', style: 'table-layout:fixed;width:100%;min-width:0' }, h('thead', null, head), body);
      var footer = h('div', { class: 'toolbar', style: 'justify-content:flex-end;margin-top:8px' });
      tableHost.append(h('div', { class: 'table-wrap' }, table), footer);
      helpers.columnTools(table, footer, columns, docs, []); sync();
    }
    function read() {
      var version = ++generation;
      return helpers.api('/api/tcdoc/documents').then(function (result) {
        if (!host.isConnected || version !== generation) return null;
        docs = (result.docs || []).map(function (doc) {
          var overview = (options.overview || []).find(function (entry) { return entry.key === doc.key; }) || {};
          return Object.assign({}, overview, doc);
        }); revision = result.revision; mustRefresh = false;
        if (!docs.some(function (doc) { return doc.key === selected; })) selected = docs.length ? docs[0].key : '';
        draw(); return result;
      }).catch(function (error) {
        if (host.isConnected && version === generation) { mustRefresh = true; sync(); notice.textContent = '清单读取失败：' + error.message; }
        throw error;
      });
    }
    function openEditor(isNew) {
      if (busy || mustRefresh) return;
      var doc = isNew ? { name: '', url: '' } : current();
      if (!doc) return;
      var overlay = h('div', { class: 'preview-overlay', role: 'dialog', 'aria-modal': 'true', 'aria-label': isNew ? '添加文档' : '编辑文档' });
      var name = h('input', { class: 'input', value: doc.name, maxlength: '200', 'aria-label': '文档名称', style: 'width:100%' });
      var url = h('input', { class: 'input', value: doc.url, type: 'url', maxlength: '2048', 'aria-label': '文档链接', style: 'width:100%' });
      var error = h('div', { class: 'small', role: 'status' });
      var close = h('button', { class: 'btn', type: 'button' }, '取消');
      var save = h('button', { class: 'btn primary', type: 'button' }, '保存');
      var reread = h('button', { class: 'btn', type: 'button', hidden: true }, '刷新清单后核对');
      var previous = document.activeElement, pending = false, closing = false;
      function leave(force) {
        if (pending || closing) return;
        if (force !== true && (name.value !== doc.name || url.value !== doc.url)) {
          closing = true;
          confirmTargets(h, '放弃修改', ['文档名称和链接有未保存修改，是否放弃当前草稿？'], '放弃修改').then(function (confirmed) {
            closing = false; if (confirmed) leave(true);
          }); return;
        }
        document.removeEventListener('keydown', key); overlay.remove(); if (previous && previous.isConnected) previous.focus();
      }
      function key(event) {
        if (event.key === 'Escape') { event.preventDefault(); leave(); }
        if (event.key === 'Tab') {
          var controls = Array.from(overlay.querySelectorAll('input,button')).filter(function (item) { return !item.disabled && !item.hidden; });
          if (event.shiftKey && document.activeElement === controls[0]) { event.preventDefault(); controls[controls.length - 1].focus(); }
          else if (!event.shiftKey && document.activeElement === controls[controls.length - 1]) { event.preventDefault(); controls[0].focus(); }
        }
      }
      function block(value) { pending = value; busy = value; name.disabled = url.disabled = close.disabled = save.disabled = value; sync(); }
      reread.addEventListener('click', function () {
        block(true); read().then(function (result) {
          if (!result || !overlay.isConnected) return;
          error.textContent = '清单已刷新，草稿保留。请核对当前清单后再保存。'; reread.hidden = true;
        }).catch(function () {}).then(function () { block(false); save.disabled = mustRefresh; });
      });
      save.addEventListener('click', function () {
        if (pending || mustRefresh) return;
        if (!name.value.trim() || !url.value.trim()) { error.textContent = '请填写文档名称和链接。'; (!name.value.trim() ? name : url).focus(); return; }
        var payload = { name: name.value.trim(), url: url.value.trim(), expected_revision: revision, confirmed: true };
        if (!isNew) payload.doc_key = doc.key;
        block(true);
        confirmTargets(h, isNew ? '添加文档' : '编辑文档', [
          isNew ? '新增：' + payload.name + ' · ' + payload.url : '文档：' + doc.name + '（' + doc.key + '）',
          isNew ? '仅更新文档清单，不自动抓取数据。' : '名称：' + doc.name + ' → ' + payload.name + '；链接：' + doc.url + ' → ' + payload.url,
          '仅更新清单，不删除历史数据。'
        ], '确认保存').then(function (confirmed) {
          if (!confirmed) { block(false); return; }
          helpers.post('/api/tcdoc/documents/' + (isNew ? 'add' : 'update'), payload).then(function (saved) {
            return read().then(function (checked) {
              if (!checked) return;
              var key = saved.selected || doc.key;
              var expected = (saved.docs || []).find(function (entry) { return entry.key === key; });
              var item = docs.find(function (entry) { return entry.key === key; });
              if (!expected || !item || item.key !== expected.key || item.name !== expected.name || item.url !== expected.url) throw new Error('回读与本次保存结果不一致');
              block(false); leave(true); notice.textContent = '文档清单已保存并回读核对。';
              if (options.onChanged) options.onChanged(key);
            });
          }).catch(function (err) {
            if (!overlay.isConnected) return;
            mustRefresh = true; error.textContent = '保存结果需核对：' + err.message + '。草稿保留，请先刷新清单，勿直接重试。';
            reread.hidden = false;
          }).then(function () { block(false); save.disabled = mustRefresh; });
        });
      });
      close.addEventListener('click', leave);
      overlay.appendChild(h('div', { class: 'preview-box', style: 'width:720px;max-width:100%;min-width:0' },
        h('div', { class: 'preview-caption' }, isNew ? '添加文档' : '编辑文档'),
        h('div', { class: 'form-grid', style: 'padding:12px;overflow:auto;min-height:0' },
          h('label', null, '文档名称 *', name), h('label', null, '文档链接 *', url),
          h('div', { class: 'muted small' }, '* 为必填'), error),
        h('div', { class: 'toolbar', style: 'padding:12px;justify-content:flex-end' }, reread, close, save)));
      document.body.appendChild(overlay); document.addEventListener('keydown', key); name.focus();
    }
    add.addEventListener('click', function () { openEditor(true); });
    edit.addEventListener('click', function () { openEditor(false); });
    refresh.addEventListener('click', function () { if (!busy) read().then(function () { notice.textContent = '清单已刷新。'; }).catch(function () {}); });
    remove.addEventListener('click', function () {
      var doc = current(); if (busy || mustRefresh || !doc) return;
      busy = true; sync();
      confirmTargets(h, '删除文档', [doc.name + '（' + doc.key + '）', '仅从文档清单移除，保留历史数据库与导出文件。'], '确认删除').then(function (confirmed) {
        if (!confirmed || !host.isConnected) { busy = false; sync(); return; }
        helpers.post('/api/tcdoc/documents/remove', { doc_key: doc.key, expected_revision: revision, confirmed: true })
          .then(function (saved) { return read().then(function () {
            if (docs.some(function (item) { return item.key === doc.key; })) throw new Error('回读仍包含该文档');
            notice.textContent = '文档已移除并回读核对，历史数据保留。';
            if (options.onChanged) options.onChanged(saved.selected || '');
          }); }).catch(function (err) { mustRefresh = true; notice.textContent = '删除结果需核对：' + err.message + '；请先刷新清单，勿重复删除。'; })
          .then(function () { busy = false; sync(); });
      });
    });
    rebuild.addEventListener('click', function () {
      if (busy || mustRefresh || !docs.length) return;
      var targets = docs.map(function (doc) { return { key: doc.key, name: doc.name }; });
      busy = true; sync();
      confirmTargets(h, '重建全部报表', [
        '将重算以下 ' + targets.length + ' 个配置文档的历史指标增量，并覆盖各自的本地指标 Excel：'
      ].concat(targets.map(function (doc) { return doc.name + '（' + doc.key + '）'; }), [
        '不重新抓取云端数据，不重建表格数据、成员名单、修订或正文。取消在文档之间检查，已完成文档保留。'
      ]), '确认重建').then(function (confirmed) {
        if (!confirmed || !host.isConnected) { busy = false; sync(); return; }
        runJob(jobs, helpers, '/api/tcdoc/reports/rebuild', { doc_keys: targets.map(function (doc) { return doc.key; }), confirmed: true }, function (result) {
          showReceipt(receipt, helpers, result, 'reports');
        }, function (job) {
          busy = false;
          if (job.status === 'error') { mustRefresh = true; notice.textContent = '重建失败：' + (job.error || '结果需核对') + '；请先刷新清单并核对已有报表，勿直接重试。'; }
          sync();
        })
          .catch(function (error) { if (host.isConnected) { mustRefresh = true; busy = false; sync(); notice.textContent = '提交结果需核对：' + error.message + '；请先刷新清单并核对报表。'; } });
      });
    });
    sync(); read().catch(function () {});
  }

  function dataTable(host, helpers, columns, rows, renderRow) {
    var h = helpers.h, sort = { order: '', asc: true }, widths = columns.map(function (column) { return column.weight || 1; });
    function draw() {
      var head = h('tr'), body = h('tbody');
      columns.forEach(function (column) {
        if (column.sortable === false) { head.appendChild(h('th', null, column.label)); return; }
        function change() { helpers.cycleSort(sort, column.key); draw(); }
        head.appendChild(h('th', { class: 'sortable', title: column.label, tabindex: '0', style: 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap',
          'aria-sort': sort.order === column.key ? sort.asc ? 'ascending' : 'descending' : 'none',
          onclick: change, onkeydown: function (event) {
            if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); change(); }
          } }, column.label + (sort.order === column.key ? sort.asc ? ' ↑' : ' ↓' : '')));
      });
      helpers.sortRows(rows, columns, sort).forEach(function (row) { body.appendChild(renderRow(row)); });
      var table = h('table', { class: 'db-table', style: 'table-layout:fixed;width:100%;min-width:0' }, h('thead', null, head), body);
      var footer = h('div', { class: 'toolbar', style: 'justify-content:flex-end;margin-top:8px' });
      host.replaceChildren(h('div', { class: 'table-wrap' }, table), footer);
      helpers.columnTools(table, footer, columns, rows, widths);
    }
    draw();
  }

  function mountUnlock(host, helpers, options) {
    var h = helpers.h, busy = false, generation = 0, candidates = [], selected = new Set(), usable = false;
    var path = h('input', { id: 'music-unlock-path', class: 'input grow', type: 'text', 'aria-label': '解密扫描路径',
      placeholder: '相对音乐目录的路径，留空 = 目录本身', style: 'max-width:100%;min-width:0' });
    var scanFile = h('button', { class: 'btn', type: 'button' }, '扫描文件');
    var scanFolder = h('button', { class: 'btn', type: 'button' }, '扫描文件夹');
    var selectAll = h('button', { class: 'btn', type: 'button', disabled: true }, '选择可解密');
    var clear = h('button', { class: 'btn', type: 'button', disabled: true }, '清除选择');
    var apply = h('button', { class: 'btn primary', type: 'button', disabled: true }, '解密选中（0）');
    var notice = h('div', { class: 'muted small', role: 'status', style: 'overflow-wrap:anywhere;margin-bottom:8px' });
    var files = h('div'), receipt = h('div'), jobs = h('div');
    host.replaceChildren(h('div', { class: 'card', style: 'margin-bottom:12px' },
      h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '音乐解密'),
      h('div', { class: 'toolbar' }, h('label', { for: 'music-unlock-path' }, '路径'), path, scanFile, scanFolder),
      h('div', { class: 'toolbar' }, selectAll, clear, apply), notice, files, receipt, jobs));
    function setBusy(value) { busy = value; if (options.onBusy) options.onBusy(value); sync(); }
    function sync() {
      path.disabled = scanFile.disabled = scanFolder.disabled = busy;
      selectAll.disabled = clear.disabled = busy || !usable;
      apply.disabled = busy || !usable || !selected.size;
      apply.textContent = '解密选中（' + selected.size + '）';
      files.querySelectorAll('input[type=checkbox]').forEach(function (box) {
        var row = candidates.find(function (item) { return item.handle === box.value; });
        box.disabled = busy || !usable || !row || row.supported !== true;
        box.checked = selected.has(box.value);
      });
    }
    function draw() {
      if (!candidates.length) { files.replaceChildren(h('div', { class: 'empty' }, '没有可显示的加密音频候选。')); sync(); return; }
      dataTable(files, helpers, [{ key: 'selected', label: '', bool: true, sortable: false, weight: 0.75 },
        { key: 'rel', label: '文件', weight: 2.25 }, { key: 'version', label: '版本' },
        { key: 'size', label: '大小' }, { key: 'reason', label: '状态 / 原因' }], candidates, function (row) {
        var box = h('input', { type: 'checkbox', value: row.handle || '', checked: selected.has(row.handle),
          disabled: busy || !usable || row.supported !== true, 'aria-label': '选择 ' + row.rel });
        box.addEventListener('change', function () {
          if (busy || !usable || row.supported !== true) return;
          if (box.checked) selected.add(row.handle); else selected.delete(row.handle);
          row.selected = box.checked; sync();
        });
        return h('tr', null, h('td', null, box),
          h('td', { class: 'ellipsis', title: row.rel }, row.rel),
          h('td', { class: 'ellipsis', title: String(row.version || '-') }, row.version || '-'),
          h('td', { class: 'num ellipsis', title: helpers.fmtBytes(row.size) }, helpers.fmtBytes(row.size)),
          h('td', { class: 'ellipsis', title: row.reason || (row.supported ? '可解密' : '不支持') }, row.reason || (row.supported ? '可解密' : '不支持')));
      }); sync();
    }
    function scan(folder) {
      if (busy || (options.canStart && !options.canStart())) return;
      var version = ++generation;
      usable = false; selected.clear(); setBusy(true); receipt.replaceChildren();
      notice.textContent = '正在扫描；扫描仅读取文件。'; sync();
      runJob(jobs, helpers, '/api/music-tag/unlock/candidates', { path: path.value, folder: folder }, function (result) {
        if (version !== generation || !host.isConnected) return;
        candidates = (result.files || []).map(function (row) { return Object.assign({}, row, { rel: row.rel || row.relative_path || row.name || '', selected: false }); });
        usable = true;
        notice.textContent = (result.summary || '扫描完成') + (result.truncated ? ' · 结果已截断，请缩小扫描范围。' : '')
          + (result.note ? ' · ' + result.note : ''); draw();
      }, function (job) {
        if (version !== generation) return;
        if (job.status !== 'done') { usable = false; notice.textContent = job.status === 'cancelled' ? '扫描已取消，请重新扫描。' : '扫描失败：' + (job.error || '请重新扫描'); }
        setBusy(false);
      }).catch(function (error) {
        if (!host.isConnected || version !== generation) return;
        usable = false; notice.textContent = '扫描未完成：' + error.message + '；路径保留，可重新扫描。'; setBusy(false);
      });
    }
    scanFile.addEventListener('click', function () { scan(false); });
    scanFolder.addEventListener('click', function () { scan(true); });
    selectAll.addEventListener('click', function () {
      if (busy || !usable) return;
      candidates.forEach(function (row) { if (row.supported === true && row.handle) { selected.add(row.handle); row.selected = true; } }); sync();
    });
    clear.addEventListener('click', function () { if (busy) return; selected.clear(); candidates.forEach(function (row) { row.selected = false; }); sync(); });
    apply.addEventListener('click', function () {
      if (busy || !usable || !selected.size || (options.canStart && !options.canStart())) return;
      var targets = candidates.filter(function (row) { return row.supported === true && selected.has(row.handle); });
      if (!targets.length) return;
      setBusy(true);
      confirmTargets(h, '解密选中音乐', ['将处理以下 ' + targets.length + ' 个文件：'].concat(
        targets.map(function (row) { return row.rel; }), ['结果逐项回显输出路径与失败原因；取消会保留已经完成的结果。']), '确认解密').then(function (confirmed) {
        if (!confirmed || !host.isConnected) { setBusy(false); return; }
        usable = false; sync(); receipt.replaceChildren();
        runJob(jobs, helpers, '/api/music-tag/unlock/decrypt', { handles: targets.map(function (row) { return row.handle; }), confirmed: true }, function (result) {
          var rows = (result.receipts || []).map(function (row) { return Object.assign({}, row, { rel: row.rel || row.relative_path || '' }); });
          receipt.replaceChildren(h('div', { class: 'small', role: 'status', style: 'margin:8px 0;overflow-wrap:anywhere' }, result.summary || '处理结束，请核对逐项结果。'));
          var list = h('div'); receipt.appendChild(list);
          var statuses = { ok: '已解密', skipped: '已跳过', failed: '失败', cancelled: '已取消' };
          if (rows.length) dataTable(list, helpers, [{ key: 'rel', label: '源文件' }, { key: 'status', label: '结果' },
            { key: 'output_rel', label: '输出文件' }, { key: 'reason', label: '说明' }], rows, function (row) {
            return h('tr', null, h('td', { class: 'ellipsis', title: row.rel }, row.rel),
              h('td', { class: 'ellipsis', title: statuses[row.status] || row.status }, statuses[row.status] || row.status),
              h('td', { class: 'ellipsis', title: row.output_rel || '' }, row.output_rel || '-'),
              h('td', { class: 'ellipsis', title: row.reason || '' }, row.reason || '-'));
          });
          notice.textContent = '本次候选已失效。请先核对输出结果，再重新扫描。';
        }, function (job) {
          if (job.status === 'error') notice.textContent = '解密失败：' + (job.error || '结果需核对') + '；请核对输出后重新扫描，勿直接重试。';
          else if (job.status === 'cancelled' && !job.result) notice.textContent = '已取消，请核对已有输出后重新扫描。';
          setBusy(false);
        }).catch(function (error) {
          if (!host.isConnected) return;
          notice.textContent = '提交结果需核对：' + error.message + '。本次候选已失效，请核对已有任务和输出后重新扫描。'; setBusy(false);
        });
      });
    });
    sync();
  }

  function mountResume(host, helpers) {
    var h = helpers.h, busy = false, generation = 0, latest = null;
    var preview = h('select', { class: 'select', 'aria-label': '恢复预览报告', style: 'width:100%;min-width:0' });
    var journal = h('select', { class: 'select', 'aria-label': '恢复执行日志', style: 'width:100%;min-width:0' });
    var refresh = h('button', { class: 'btn', type: 'button' }, '刷新报告列表');
    var check = h('button', { class: 'btn', type: 'button', disabled: true }, '核对日志恢复');
    var apply = h('button', { class: 'btn primary', type: 'button', disabled: true, title: '请先核对日志恢复' }, '恢复执行');
    var notice = h('div', { class: 'muted small', role: 'status', style: 'overflow-wrap:anywhere;margin-bottom:8px' });
    var resultHost = h('div'), jobs = h('div');
    host.replaceChildren(h('div', { class: 'card', style: 'margin-bottom:12px' },
      h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '歌单日志恢复'),
      h('div', { class: 'form-grid', style: 'margin-bottom:8px' },
        h('label', null, '预览报告', preview), h('label', null, '执行日志', journal)),
      h('div', { class: 'toolbar' }, refresh, check, apply), notice, resultHost, jobs));
    function sync() {
      preview.disabled = journal.disabled = refresh.disabled = busy;
      check.disabled = busy || !preview.value || !journal.value;
      apply.disabled = busy || !latest || latest.can_apply !== true;
      apply.textContent = latest && latest.can_apply !== true ? '恢复执行（受阻）' : '恢复执行';
      apply.title = latest ? (latest.block_reason || '仅向已核对歌单追加缺失曲目') : '请先核对日志恢复';
    }
    function invalidate() { latest = null; ++generation; resultHost.replaceChildren(); sync(); }
    preview.addEventListener('change', invalidate); journal.addEventListener('change', invalidate);
    function readOptions() {
      if (busy) return;
      var oldPreview = preview.value, oldJournal = journal.value, version = ++generation;
      busy = true; latest = null; resultHost.replaceChildren(); sync();
      helpers.api('/api/music-playlist/resume/options').then(function (result) {
        if (!host.isConnected || version !== generation) return;
        function fill(select, rows, old, empty) {
          select.replaceChildren(h('option', { value: '' }, empty));
          rows.forEach(function (name) { select.appendChild(h('option', { value: name }, name)); });
          if (rows.indexOf(old) >= 0) select.value = old;
        }
        fill(preview, result.preview_reports || [], oldPreview, '选择 preview_*.json');
        fill(journal, result.journal_reports || [], oldJournal, '选择 journal_*.json');
        notice.textContent = (result.note || '选择同一次计划的预览报告和执行日志。')
          + (result.truncated ? ' · 报告列表已截断。' : '');
      }).catch(function (error) { if (host.isConnected && version === generation) notice.textContent = '报告列表读取失败：' + error.message + '；当前选择保留，可刷新。'; })
        .then(function () { if (version === generation) { busy = false; sync(); } });
    }
    refresh.addEventListener('click', readOptions);
    check.addEventListener('click', function () {
      if (busy || !preview.value || !journal.value) return;
      var version = ++generation, pair = { preview_report: preview.value, journal_report: journal.value };
      busy = true; latest = null; resultHost.replaceChildren(); sync();
      runJob(jobs, helpers, '/api/music-playlist/resume/preview', pair, function (result) {
        if (version !== generation || !host.isConnected) return;
        latest = result;
        var yesNo = function (value) { return value === true ? '已验证' : '未验证'; };
        notice.textContent = result.summary || '日志核对已完成。';
        resultHost.replaceChildren(h('div', { class: 'small', style: 'overflow-wrap:anywhere;margin-bottom:8px' },
          (result.platform || '-') + ' · ' + (result.playlist_name || '-') + '（' + (result.playlist_id || '-') + '）'),
          h('div', { class: 'muted small', style: 'margin-bottom:8px' }, '已选 ' + (result.selected_count || 0)
            + ' 首 · 日志已记录 ' + (result.already_added || 0) + ' 首 · 实时已存在 '
            + (result.live_present == null ? '未核对' : result.live_present + ' 首') + ' · 待添加 ' + (result.remaining || 0) + ' 首'),
          h('div', { class: 'muted small', style: 'overflow-wrap:anywhere;margin-bottom:8px' },
            '计划绑定：' + yesNo(result.plan_binding_verified) + ' · 账号：' + yesNo(result.account_verified) + ' · 歌单归属：' + yesNo(result.ownership_verified)),
          h('div', { class: 'small', role: 'status', style: 'overflow-wrap:anywhere;margin-bottom:8px' },
            result.can_apply === true ? '核对已通过，仅追加缺失曲目；执行前及每批写后会再次核对。'
              : '恢复执行受阻：' + (result.block_reason || (result.block_reasons || []).join('；') || '当前平台未提供受支持的恢复写入接口')));
        var rows = result.rows || [], tableHost = h('div'); resultHost.appendChild(tableHost);
        function rowStatus(row) {
          if (row.live_status === 'present') return '实时已存在';
          if (row.live_status === 'missing') return '实时待添加';
          return row.status === 'already_added' ? '日志已记录' : '日志未记录';
        }
        if (rows.length) dataTable(tableHost, helpers, [{ key: 'title', label: '歌曲' }, { key: 'song_id', label: '歌曲 ID' }, { key: 'status', label: '核对状态' }], rows, function (row) {
          return h('tr', null, h('td', { class: 'ellipsis', title: row.title }, row.title),
            h('td', { class: 'ellipsis', title: row.song_id }, row.song_id),
            h('td', { class: 'ellipsis', title: rowStatus(row) }, rowStatus(row)));
        });
      }, function (job) {
        if (version !== generation) return;
        if (job.status === 'error') notice.textContent = '核对失败：' + (job.error || '请检查报告配对') + '；报告选择保留。';
        if (job.status === 'cancelled') notice.textContent = '核对已取消；报告选择保留。';
        busy = false; sync();
      }).catch(function (error) {
        if (!host.isConnected || version !== generation) return;
        notice.textContent = '核对未完成：' + error.message + '；报告选择保留，可重新核对。'; busy = false; sync();
      });
    });
    apply.addEventListener('click', function () {
      if (busy || !latest || latest.can_apply !== true) return;
      var chosen = latest, version = ++generation;
      busy = true; sync();
      confirmTargets(h, '恢复歌单', [
        chosen.playlist_name + '（' + chosen.playlist_id + '）',
        '将向此' + ({ qq: 'QQ音乐', netease: '网易云音乐', kugou: '酷狗音乐', kuwo: '酷我音乐', '5sing': '5sing' }[chosen.platform] || chosen.platform) + '歌单添加 '
          + chosen.remaining + ' 首实时缺失曲目；不新建、不排序、不回填活动文档。',
        '每批回读确认；取消保留已确认结果，未知响应停止且不会自动重试。'
      ], '确认恢复').then(function (confirmed) {
        if (!confirmed || !host.isConnected || version !== generation) { busy = false; sync(); return; }
        latest = null; sync();
        runJob(jobs, helpers, '/api/music-playlist/resume/apply', { resume_id: chosen.resume_id, confirmed: true }, function (result) {
          if (version !== generation || !host.isConnected) return;
          notice.textContent = result.summary || '恢复已结束，请核对回执后重新预览。';
          resultHost.replaceChildren(h('div', { class: 'small', role: 'status', style: 'overflow-wrap:anywhere;margin-bottom:8px' },
            result.summary || '恢复回执已返回；再次操作前请重新核对。'));
          var rows = [];
          (result.receipts || []).forEach(function (receipt) {
            (receipt.song_ids || []).forEach(function (id) {
              rows.push({ song_id: id, status: receipt.added && receipt.added.indexOf(id) >= 0
                ? '回读已确认' : receipt.status === 'unknown' ? '结果待确认' : '回读未确认' });
            });
          });
          if (rows.length) {
            var tableHost = h('div'); resultHost.appendChild(tableHost);
            dataTable(tableHost, helpers, [{ key: 'song_id', label: '歌曲 ID' }, { key: 'status', label: '恢复回执' }], rows, function (row) {
              return h('tr', null, h('td', { class: 'ellipsis', title: row.song_id }, row.song_id), h('td', null, row.status));
            });
          }
        }, function (job) {
          if (version !== generation) return;
          if (job.status === 'error') notice.textContent = '恢复未完成：' + (job.error || '请重新核对歌单与日志') + '；旧预览已失效，请重新核对。';
          if (job.status === 'cancelled' && !job.result) notice.textContent = '恢复已取消；再次操作前请重新核对。';
          busy = false; sync();
        }).catch(function (error) {
          if (!host.isConnected || version !== generation) return;
          notice.textContent = '恢复提交状态待确认：' + error.message + '；请先核对任务与歌单，再重新预览。'; busy = false; sync();
        });
      });
    });
    readOptions();
  }

  window.MaintenanceActions = { mountDocuments: mountDocuments, mountFetch: mountFetch,
    mountUnlock: mountUnlock, mountResume: mountResume };
})();
