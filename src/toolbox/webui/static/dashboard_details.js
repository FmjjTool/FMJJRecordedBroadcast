(function () {
  'use strict';
  window.DashboardDetails = {
    mount: function (root, ctx) {
      var h = ctx.h, saved = ctx.state, current = ctx.current;
      var readSerial = 0, detailSerial = 0, watchSerial = 0, watchLoading = false;
      var watchStatus = h('div', { class: 'small', role: 'status', 'aria-live': 'polite' });
      var watchBody = h('div', {});
      var watchReload = h('button', { class: 'btn', type: 'button', onclick: loadWatch }, '重新读取观察范围');
      var watchSave = h('button', { class: 'btn primary', type: 'button', onclick: confirmSave }, '保存观察范围');
      var watchCard = h('section', { class: 'card dashboard-watch' },
        h('div', { class: 'home-card-head' }, h('h2', { class: 'card-title' }, '观察账号'), watchReload),
        watchBody, h('div', { class: 'toolbar', style: 'margin-top:10px;flex-wrap:wrap' }, watchStatus, watchSave));
      var source = h('select', { class: 'select', 'aria-label': '最近变化来源' });
      [['all', '全部来源'], ['tracker', '网媒账号'], ['music', '音乐账号'], ['tcdoc', '文档指标'], ['tables', '表格变更']].forEach(function (item) {
        source.appendChild(h('option', { value: item[0] }, item[1]));
      });
      source.value = saved.source || 'all';
      var pageSize = h('select', { class: 'select', 'aria-label': '变化每页条数' });
      [20, 50, 100].forEach(function (n) { pageSize.appendChild(h('option', { value: n }, '每页 ' + n + ' 条')); });
      pageSize.value = String(saved.pageSize || 20);
      var reload = h('button', { class: 'btn', type: 'button', onclick: loadChanges }, '刷新最近变化');
      var changesStatus = h('div', { class: 'small', role: 'status', 'aria-live': 'polite' });
      var tableHost = h('div', { style: 'min-width:0' });
      var pager = h('div', { class: 'toolbar', style: 'margin-top:10px;flex-wrap:wrap' });
      var detailHost = h('div', { class: 'dashboard-record-detail', 'aria-live': 'polite' });
      var changesCard = h('section', { class: 'card dashboard-changes' },
        h('div', { class: 'home-card-head' }, h('h2', { class: 'card-title' }, '最近变化'),
          h('div', { class: 'toolbar', style: 'flex-wrap:wrap' }, source, pageSize, reload)), changesStatus, tableHost, pager, detailHost);
      root.appendChild(watchCard); root.appendChild(changesCard);
      saved.view = { watch: drawWatch, changes: loadChanges, afterSave: function () {
        if (current()) { loadChanges(); if (ctx.onSaved) ctx.onSaved(); }
      } };

      function notifyWatch() { if (saved.view) saved.view.watch(); }
      function syncWatch() {
        if (!current()) return;
        var locked = !!saved.activity || watchLoading;
        watchReload.disabled = locked; watchSave.disabled = locked || !saved.watch || !!saved.unknown;
        watchBody.querySelectorAll('input,button').forEach(function (node) {
          node.disabled = locked || (node.dataset.watchAccount === '1' && saved.draft && saved.draft.all);
        });
        if (saved.message) watchStatus.textContent = saved.message;
      }
      function drawWatch() {
        if (!current()) return;
        watchBody.replaceChildren();
        var data = saved.watch;
        if (!data) { watchStatus.textContent = saved.message || '正在读取观察账号…'; syncWatch(); return; }
        if (!saved.draft) saved.draft = { all: data.selection === null, ids: (data.selection || []).slice() };
        var draft = saved.draft;
        var all = h('input', { type: 'checkbox', checked: draft.all, 'aria-label': '默认观察全部账号' });
        all.addEventListener('change', function () { saved.message = ''; draft.all = all.checked; drawWatch(); });
        watchBody.appendChild(h('label', { class: 'check' }, all, '默认观察全部账号'));
        var selection = new Set(draft.ids);
        var accounts = h('div', { class: 'dashboard-watch-accounts' });
        (data.accounts || []).forEach(function (account) {
          var input = h('input', { type: 'checkbox', checked: draft.all || selection.has(account.account_id),
            disabled: draft.all, 'data-watch-account': '1', 'aria-label': '观察 ' + account.name + '（' + account.platform_label + '）' });
          input.addEventListener('change', function () {
            var ids = new Set(draft.ids); if (input.checked) ids.add(account.account_id); else ids.delete(account.account_id);
            saved.message = ''; draft.ids = Array.from(ids); updateWatchCount();
          });
          accounts.appendChild(h('label', { class: 'dashboard-watch-account' }, input,
            h('span', {}, h('span', {}, account.name), h('span', { class: 'muted small' }, account.source_label + ' · ' + account.platform_label))));
        });
        watchBody.appendChild(accounts);
        if (!data.accounts.length) watchBody.appendChild(h('div', { class: 'muted small' }, '尚无可观察账号，配置账号后重新读取。'));
        updateWatchCount(); syncWatch();
        watchBody.querySelectorAll('input').forEach(function (input) {
          if (input !== all) input.disabled = !!saved.activity || watchLoading || draft.all;
        });
      }
      function updateWatchCount() {
        if (!current() || !saved.watch || !saved.draft) return;
        if (saved.activity) watchStatus.textContent = '正在保存观察范围；不会自动重发。';
        else if (saved.unknown) watchStatus.textContent = saved.message || '保存结果未核实，请重新读取观察范围。';
        else watchStatus.textContent = saved.message || (saved.draft.all ? '默认观察全部 ' + saved.watch.total + ' 个账号。'
          : '本次选择 ' + saved.draft.ids.length + ' / ' + saved.watch.total + ' 个账号；不选任何账号表示不观察账号记录。');
      }
      function loadWatch() {
        if (!current() || saved.activity) return;
        var serial = ++watchSerial; watchLoading = true; syncWatch();
        watchStatus.textContent = '正在读取观察账号…';
        return ctx.api('/api/dashboard/watch-settings').then(function (data) {
          if (!current() || serial !== watchSerial) return;
          if (!data || !Array.isArray(data.accounts) || !data.revision) throw new Error('观察范围响应无效');
          saved.watch = data; saved.draft = null; saved.unknown = false; saved.message = ''; drawWatch();
        }).catch(function () {
          if (!current() || serial !== watchSerial) return;
          saved.unknown = true; saved.message = '观察账号读取失败，请重新读取后再保存。';
          watchStatus.textContent = saved.message;
        }).finally(function () { if (current() && serial === watchSerial) { watchLoading = false; syncWatch(); } });
      }
      function confirmSave() {
        if (!current() || saved.activity || saved.unknown || !saved.watch || !saved.draft) return;
        var data = saved.watch, draft = saved.draft;
        var payload = { revision: data.revision, selection: draft.all ? null : draft.ids.slice(), confirmed: true };
        var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
        var confirm = h('button', { class: 'btn primary', type: 'button' }, '保存观察范围');
        var dialog = h('div', { class: 'card dashboard-confirm', role: 'dialog', 'aria-modal': 'true', 'aria-label': '保存观察范围' },
          h('div', { class: 'row-title' }, '保存观察范围'),
          h('p', {}, payload.selection === null ? '默认观察全部 ' + data.total + ' 个账号，后续新增账号也会纳入。'
            : '只观察选中的 ' + payload.selection.length + ' 个账号。'),
          h('p', { class: 'muted small' }, '这会更新工作台的账号观察范围，并重新读取本地变化列表。'),
          h('div', { class: 'toolbar', style: 'justify-content:flex-end;flex-wrap:wrap' }, cancel, confirm));
        var overlay = h('div', { class: 'dashboard-confirm-backdrop' }, dialog); root.appendChild(overlay);
        var finished = false, previous = document.activeElement;
        var observer = new MutationObserver(function () { if (!current()) close(false); });
        observer.observe(document.body, { childList: true, subtree: true });
        function close(approved) {
          if (finished) return; finished = true; observer.disconnect(); overlay.remove();
          if (current() && previous && previous.isConnected) previous.focus();
          if (approved && current()) save(payload);
        }
        cancel.addEventListener('click', function () { close(false); });
        confirm.addEventListener('click', function () { close(true); });
        overlay.addEventListener('keydown', function (event) {
          if (event.key === 'Escape') { event.preventDefault(); close(false); }
          else if (event.key === 'Enter') event.preventDefault();
          else if (event.key === 'Tab') { event.preventDefault(); (document.activeElement === cancel ? confirm : cancel).focus(); }
        });
        cancel.focus();
      }
      function save(payload) {
        if (saved.activity) return;
        var op = {}; saved.activity = op; saved.message = ''; syncWatch(); updateWatchCount();
        ctx.post('/api/dashboard/watch-settings', payload).then(function (data) {
          if (saved.activity !== op) return;
          if (!data || !Array.isArray(data.accounts) || !data.revision) throw new Error('保存结果无效');
          saved.watch = data; saved.draft = null; saved.unknown = false; saved.message = '观察范围已保存并核对。';
          saved.activity = null; notifyWatch();
          if (saved.view) saved.view.afterSave();
        }).catch(function () {
          if (saved.activity !== op) return;
          saved.activity = null; saved.unknown = true; saved.message = '观察范围保存未核实，请重新读取核对后再保存；不会自动重发。'; notifyWatch();
        });
      }
      source.addEventListener('change', function () { saved.source = source.value; saved.page = 1; loadChanges(); });
      pageSize.addEventListener('change', function () { saved.pageSize = Number(pageSize.value); saved.page = 1; loadChanges(); });
      function loadChanges() {
        if (!current()) return;
        var serial = ++readSerial; ++detailSerial; detailHost.replaceChildren();
        tableHost.replaceChildren(); pager.replaceChildren(); reload.disabled = true;
        changesStatus.textContent = '正在读取本地变化记录…';
        var sort = saved.sort || (saved.sort = { order: '', asc: true });
        var query = new URLSearchParams({ source: saved.source || 'all', page: String(saved.page || 1),
          page_size: String(saved.pageSize || 20), order: sort.order || 'time', direction: sort.order ? (sort.asc ? 'asc' : 'desc') : 'desc' });
        return ctx.api('/api/dashboard/changes?' + query).then(function (data) {
          if (!current() || serial !== readSerial) return;
          if (!data || !Array.isArray(data.rows) || !Array.isArray(data.sources)) throw new Error('变化列表响应无效');
          drawChanges(data);
        }).catch(function () {
          if (!current() || serial !== readSerial) return;
          changesStatus.textContent = '最近变化读取失败，请刷新重试。';
        }).finally(function () { if (current() && serial === readSerial) reload.disabled = false; });
      }
      function drawChanges(data) {
        var errors = data.sources.filter(function (item) { return item.state === 'error'; });
        var names = { tracker: '网媒账号', music: '音乐账号', tcdoc: '文档指标', tables: '表格变更' };
        changesStatus.textContent = (errors.length ? '部分来源读取失败：' + errors.map(function (item) { return names[item.source] || item.source; }).join('、') + '。' : '')
          + (data.windowed ? '当前展示最近 ' + data.window_limit + ' 条记录窗口，非完整历史。' : '已读取本地记录。');
        if (!data.rows.length) tableHost.appendChild(h('div', { class: 'muted small', style: 'margin-top:12px' },
          errors.length ? '当前来源未取得可展示记录，可切换来源或刷新重试。' : '当前观察范围尚无变化记录，可切换来源或调整观察账号后刷新。'));
        else {
          var columns = [{ key: 'time', label: '时间', sort: 'time' }, { key: 'source_label', label: '来源', sort: 'source' },
            { key: 'title', label: '记录', sort: 'title' }, { key: 'summary', label: '变化摘要' }, { key: 'action', label: '操作' }];
          var head = h('tr', {}), tbody = h('tbody', {});
          var sort = saved.sort;
          columns.forEach(function (column) {
            var th = h('th', {}, column.label);
            if (column.sort) {
              th.tabIndex = 0; th.classList.add('sortable');
              th.setAttribute('aria-sort', sort.order === column.sort ? (sort.asc ? 'ascending' : 'descending') : 'none');
              if (sort.order === column.sort) th.appendChild(document.createTextNode(sort.asc ? ' ↑' : ' ↓'));
              function change() { ctx.cycleSort(sort, column.sort); saved.page = 1; loadChanges(); }
              th.addEventListener('click', change); th.addEventListener('keydown', function (event) {
                if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); change(); }
              });
            }
            head.appendChild(th);
          });
          data.rows.forEach(function (row) {
            var tr = h('tr', {});
            columns.forEach(function (column) {
              var cell = h('td', { 'data-label': column.label });
              if (column.key === 'action') cell.appendChild(h('button', { class: 'btn mini', type: 'button',
                'aria-label': '查看记录 ' + row.title, onclick: function () { loadDetail(row); } }, '查看详情'));
              else cell.textContent = row[column.key] == null ? '' : String(row[column.key]);
              tr.appendChild(cell);
            });
            tbody.appendChild(tr);
          });
          var table = h('table', { class: 'table dashboard-record-table' }, h('thead', {}, head), tbody);
          tableHost.appendChild(table);
          ctx.columnTools(table, pager, columns, data.rows, saved.columns || (saved.columns = []));
        }
        var pages = Math.max(1, Math.ceil(data.total / data.page_size));
        function move(label, page, disabled) { return h('button', { class: 'btn mini', type: 'button', disabled: disabled,
          onclick: function () { saved.page = page; loadChanges(); } }, label); }
        pager.appendChild(h('span', { class: 'muted small' }, '第 ' + data.page + ' / ' + pages + ' 页 · 共 ' + data.total + ' 条'));
        pager.appendChild(move('首页', 1, data.page <= 1)); pager.appendChild(move('上一页', data.page - 1, data.page <= 1));
        pager.appendChild(move('下一页', data.page + 1, data.page >= pages)); pager.appendChild(move('末页', pages, data.page >= pages));
      }
      function loadDetail(row) {
        if (!current()) return;
        var serial = ++detailSerial;
        detailHost.replaceChildren(h('div', { class: 'small', role: 'status' }, '正在读取记录详情…'));
        return ctx.api('/api/dashboard/record?record_id=' + encodeURIComponent(row.record_id)).then(function (data) {
          if (!current() || serial !== detailSerial) return;
          if (!data || !data.record || data.record.record_id !== row.record_id || data.readonly !== true) throw new Error('记录详情响应无效');
          drawDetail(data.record);
        }).catch(function () {
          if (!current() || serial !== detailSerial) return;
          detailHost.replaceChildren(h('div', { class: 'error small' }, '记录已变化、超出观察范围或读取失败，请刷新列表后重新打开。'));
        });
      }
      function drawDetail(record) {
        var close = h('button', { class: 'btn mini', type: 'button', onclick: function () { ++detailSerial; detailHost.replaceChildren(); } }, '关闭详情');
        var panel = h('section', { class: 'card', style: 'margin-top:12px;min-width:0' },
          h('div', { class: 'home-card-head' }, h('h3', { class: 'row-title' }, record.title), close),
          h('div', { class: 'muted small' }, record.source_label + ' · ' + record.time),
          h('p', { class: 'small' }, record.summary));
        var labels = { account_id: '账号记录编号', name: '名称', platform: '平台', time: '记录时间', current: '本次指标', previous: '上次指标', deltas: '可比增减',
          fans: '粉丝数', following: '关注数', likes: '获赞数', video_count: '视频数', weibo_count: '动态数', sign: '简介', official_title: '认证名称',
          verified_reason: '认证原因', verified: '是否认证', level: '等级', error: '状态说明', fans_source: '粉丝数口径', fans_approximate: '约数',
          interactions: '互动数', listens: '收听数', songs: '歌曲数', albums: '专辑数', mvs: 'MV数', works: '作品数', region: '地区', birthday: '生日', extra: '其它指标',
          date: '日期', views: '浏览量', members: '成员数', readers: '已查看人数', views_delta: '浏览增量', members_delta: '成员增量',
          table: '表格', kind: '变更类型', summary: '摘要', before: '变更前', after: '变更后' };
        function valueNode(value, depth) {
          if (value === null || value === undefined) return h('span', { class: 'muted' }, '—');
          if (typeof value !== 'object') return h('span', {}, typeof value === 'boolean' ? (value ? '是' : '否') : String(value));
          var keys = Object.keys(value);
          if (!keys.length) return h('span', { class: 'muted' }, '无可展示字段');
          var list = h('dl', { class: 'dashboard-record-fields' });
          keys.forEach(function (key) {
            if (key === 'account_id') return;
            list.appendChild(h('div', {}, h('dt', {}, labels[key] || key), h('dd', {}, depth < 12 ? valueNode(value[key], depth + 1) : '内容层级过深')));
          });
          return list;
        }
        panel.appendChild(valueNode(record.detail, 0)); detailHost.replaceChildren(panel);
      }
      if (saved.watch) drawWatch(); else loadWatch();
      loadChanges();
    }
  };
}());
