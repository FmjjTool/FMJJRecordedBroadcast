(function () {
  'use strict';

  var ID = /^[a-f0-9]{32}$/;
  var COLUMNS = [
    { key: 'dt', label: '时间' }, { key: 'channel', label: '频道' },
    { key: 'author', label: '作者' }, { key: 'likes', label: '赞', numeric: true },
    { key: 'comments', label: '评论', numeric: true },
    { key: 'reposts', label: '转发', numeric: true },
    { key: 'pics', label: '图片', numeric: true },
    { key: 'region', label: '地区' }, { key: 'source', label: '设备' },
    { key: 'text', label: '正文' }
  ];
  var DIMENSIONS = [
    { key: 'channels', label: '频道', columns: [
      { key: 'name', label: '频道' }, { key: 'count', label: '原始条数', numeric: true },
      { key: 'avg_likes', label: '平均赞', numeric: true, decimal: true },
      { key: 'median_likes', label: '赞中位数', numeric: true, decimal: true },
      { key: 'max_likes', label: '最高赞', numeric: true },
      { key: 'pic_rate', label: '带图比例', numeric: true, percent: true },
      { key: 'authors', label: '作者数', numeric: true },
      { key: 'start', label: '起始日期' }, { key: 'end', label: '结束日期' }
    ] },
    { key: 'authors_top', label: '作者发帖 Top 10', columns: [
      { key: 'author', label: '作者' }, { key: 'count', label: '帖子数', numeric: true }
    ] },
    { key: 'likes_top', label: '作者获赞 Top 10', columns: [
      { key: 'author', label: '作者' }, { key: 'likes', label: '累计赞', numeric: true },
      { key: 'max_likes', label: '单帖最高赞', numeric: true }
    ] },
    { key: 'months', label: '月份（最近 12 个有记录月份）', columns: [
      { key: 'month', label: '月份' }, { key: 'count', label: '帖子数', numeric: true },
      { key: 'likes', label: '累计赞', numeric: true },
      { key: 'avg_likes', label: '平均赞', numeric: true, decimal: true },
      { key: 'max_likes', label: '最高赞', numeric: true }
    ] },
    { key: 'sources_top', label: '设备 Top 10', columns: [
      { key: 'name', label: '设备' }, { key: 'count', label: '帖子数', numeric: true }
    ] },
    { key: 'regions_top', label: '地区 Top 10', columns: [
      { key: 'name', label: '地区' }, { key: 'count', label: '帖子数', numeric: true }
    ] },
    { key: 'hours', label: '发布小时', columns: [
      { key: 'hour', label: '小时', numeric: true },
      { key: 'count', label: '帖子数', numeric: true }
    ] },
    { key: 'weekdays', label: '发布星期', columns: [
      { key: 'label', label: '星期' }, { key: 'count', label: '帖子数', numeric: true }
    ] }
  ];

  function installStyle() {
    if (document.getElementById('chaohua-results-style')) return;
    var style = document.createElement('style');
    style.id = 'chaohua-results-style';
    style.textContent = [
      '.chaohua-results{min-width:0;max-width:100%}',
      '.chaohua-results .cr-summary{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin-bottom:12px}',
      '.chaohua-results .cr-summary .stat{min-width:0;padding:12px}',
      '.chaohua-results .cr-summary .value{font-size:22px;overflow-wrap:anywhere}',
      '.chaohua-results .cr-meta,.chaohua-results .cr-scope,.chaohua-results .cr-note{font-size:12px;line-height:1.6;color:var(--muted);overflow-wrap:anywhere;margin:0 0 12px}',
      '.chaohua-results .cr-controls{display:flex;flex-wrap:wrap;gap:8px;align-items:flex-end;margin:0 0 12px}',
      '.chaohua-results .cr-field{display:flex;flex-direction:column;gap:4px;min-width:0;font-size:12px;color:var(--muted)}',
      '.chaohua-results .cr-field .select,.chaohua-results .cr-field .input{width:100%;min-width:0;color:var(--text)}',
      '.chaohua-results .cr-search{flex:1;min-width:160px}',
      '.chaohua-results .cr-channel{max-width:240px;min-width:120px}',
      '.chaohua-results .cr-columns{margin:0 0 12px;font-size:12px;color:var(--muted)}',
      '.chaohua-results .cr-columns summary{cursor:pointer;width:fit-content}',
      '.chaohua-results .cr-column-options{display:flex;flex-wrap:wrap;gap:8px 12px;padding-top:8px}',
      '.chaohua-results .cr-column-options label{display:flex;align-items:center;gap:4px;color:var(--text)}',
      '.chaohua-results .cr-table{min-width:0;width:100%;table-layout:fixed}',
      '.chaohua-results .cr-table th,.chaohua-results .cr-table td{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;padding:8px}',
      '.chaohua-results .cr-table .num{text-align:right}',
      '.chaohua-results .cr-sort{display:block;width:100%;border:0;padding:0;background:none;color:inherit;text-align:inherit;cursor:pointer;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:inherit}',
      '.chaohua-results .cr-sort:focus-visible{outline:1px solid var(--accent);outline-offset:-1px}',
      '.chaohua-results .cr-footer{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:12px}',
      '.chaohua-results .cr-footer .pager{margin:0;flex:1;flex-wrap:wrap}',
      '.chaohua-results .cr-status{padding:16px;color:var(--muted);line-height:1.6;overflow-wrap:anywhere}',
      '.chaohua-results .cr-status.is-error{color:var(--danger)}',
      '.chaohua-results .cr-status .btn{display:block;margin-top:8px}',
      '.chaohua-results .cr-detail{margin-top:12px;padding:12px;border:1px solid var(--border);border-radius:8px;background:var(--panel-2)}',
      '.chaohua-results .cr-detail-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px}',
      '.chaohua-results .cr-detail-head strong{flex:1;min-width:0;font-size:14px;overflow-wrap:anywhere}',
      '.chaohua-results .cr-detail dl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:4px 12px;font-size:12px;margin:8px 0}',
      '.chaohua-results .cr-detail dt{color:var(--muted)}',
      '.chaohua-results .cr-detail dd{margin:0;overflow-wrap:anywhere}',
      '.chaohua-results .cr-fulltext{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;line-height:1.7;margin:12px 0 0}',
      '@media(max-width:720px){.chaohua-results .cr-summary{grid-template-columns:repeat(2,minmax(0,1fr))}.chaohua-results .cr-table th,.chaohua-results .cr-table td{padding:6px}.chaohua-results .cr-footer .pager{flex-basis:100%;justify-content:flex-start}.chaohua-results .cr-controls .cr-field{flex:1}.chaohua-results .cr-controls .cr-search{flex-basis:100%}.chaohua-results .cr-channel{max-width:none}.chaohua-results .cr-controls>.btn{flex:1}.chaohua-results .cr-detail{padding:8px}}'
    ].join('\n');
    document.head.appendChild(style);
  }

  window.createChaohuaResultsView = function (options) {
    var opts = options || {};
    var h = opts.h, host = opts.host;
    ['h', 'post', 'pager', 'statCard', 'fmtNumber', 'columnTools', 'cycleSort', 'sortRows'].forEach(function (key) {
      if (typeof opts[key] !== 'function') throw new Error('超话结果组件缺少 ' + key);
    });
    if (!host || typeof host.replaceChildren !== 'function') throw new Error('超话结果组件缺少容器');
    installStyle();
    var root = h('section', { class: 'card chaohua-results', 'aria-label': '超话本次结果' });
    host.replaceChildren(root);
    var alive = true, serial = 0, detailSerial = 0, resultId = '', data = null;
    var page = 1, pageSize = 50, channel = '', keyword = '', tab = 'details';
    var order = { order: '', asc: true }, statsOrder = { order: '', asc: true };
    var dimension = DIMENSIONS[0], visible = {}, customColumns = {}, weights = {};
    var summary, meta, tabs, controls, scope, tableHost, detailHost, note;
    var channelSelect, keywordInput, sizeSelect, detailButton, statsButton;
    var resizeTimer = null;

    function current() {
      return alive && (!opts.isCurrent || opts.isCurrent());
    }
    function text(value) { return value == null || value === '' ? '—' : String(value); }
    function errorText(error) {
      return error && typeof error.message === 'string' ? error.message.slice(0, 300) : '请稍后重试';
    }
    function status(where, message, failed, retry) {
      var box = h('div', { class: 'cr-status' + (failed ? ' is-error' : ''), role: failed ? 'alert' : 'status' }, message);
      if (retry) box.appendChild(h('button', { class: 'btn', type: 'button', onclick: retry }, '重试'));
      where.replaceChildren(box);
    }
    function safeUrl(value) {
      return typeof value === 'string' && /^https:\/\/(?:www\.)?weibo\.com\/[A-Za-z0-9_/-]{1,300}$/.test(value) ? value : '';
    }
    function hideDetail() {
      detailSerial += 1;
      if (detailHost) detailHost.replaceChildren();
    }
    function field(label, node, className) {
      return h('label', { class: 'cr-field ' + (className || '') }, h('span', {}, label), node);
    }
    function makeFrame() {
      summary = h('div', { class: 'cr-summary' });
      meta = h('p', { class: 'cr-meta' });
      detailButton = h('button', { class: 'tab active', type: 'button', onclick: function () { switchTab('details'); } }, '本次明细');
      statsButton = h('button', { class: 'tab', type: 'button', onclick: function () { switchTab('statistics'); } }, '多维统计');
      tabs = h('div', { class: 'tabs', 'aria-label': '本次结果视图' }, detailButton, statsButton);
      controls = h('div');
      scope = h('p', { class: 'cr-scope' });
      tableHost = h('div');
      detailHost = h('div');
      note = h('p', { class: 'cr-note' });
      root.replaceChildren(summary, meta, tabs, controls, scope, tableHost, detailHost, note);
      drawControls();
      updateTabs();
    }
    function updateTabs() {
      detailButton.className = 'tab' + (tab === 'details' ? ' active' : '');
      statsButton.className = 'tab' + (tab === 'statistics' ? ' active' : '');
      detailButton.setAttribute('aria-pressed', String(tab === 'details'));
      statsButton.setAttribute('aria-pressed', String(tab === 'statistics'));
      scope.textContent = data ? (tab === 'details' ? data.detail_scope : data.statistics_scope) : '';
    }
    function switchTab(value) {
      if (!current() || value === tab) return;
      tab = value;
      hideDetail();
      updateTabs();
      drawControls();
      drawTable();
    }
    function applyFilters() {
      if (!current()) return;
      channel = channelSelect.value;
      keyword = keywordInput.value.trim();
      pageSize = Number(sizeSelect.value);
      page = 1;
      load();
    }
    function drawControls() {
      if (tab === 'statistics') {
        var select = h('select', { class: 'select', 'aria-label': '统计维度' }, DIMENSIONS.map(function (item) {
          return h('option', { value: item.key, selected: item.key === dimension.key }, item.label);
        }));
        select.addEventListener('change', function () {
          if (!current()) return;
          dimension = DIMENSIONS.find(function (item) { return item.key === select.value; });
          statsOrder = { order: '', asc: true };
          drawTable();
        });
        controls.replaceChildren(h('div', { class: 'cr-controls' }, field('统计维度', select)));
        return;
      }
      channelSelect = h('select', { class: 'select', 'aria-label': '明细频道' }, h('option', { value: '' }, '全部频道'));
      ((data && data.channels) || []).forEach(function (item) {
        channelSelect.appendChild(h('option', { value: item.name }, item.name + '（' + opts.fmtNumber(item.count) + '）'));
      });
      channelSelect.value = channel;
      keywordInput = h('input', { class: 'input', type: 'search', maxlength: 128, value: keyword,
        placeholder: '作者或正文中的字面关键词', 'aria-label': '作者或正文关键词' });
      sizeSelect = h('select', { class: 'select', 'aria-label': '每页条数' }, [50, 100].map(function (size) {
        return h('option', { value: size, selected: size === pageSize }, size + ' 条 / 页');
      }));
      var form = h('form', { class: 'cr-controls', onsubmit: function (event) { event.preventDefault(); applyFilters(); } },
        field('频道', channelSelect, 'cr-channel'), field('作者 / 正文', keywordInput, 'cr-search'), field('每页', sizeSelect),
        h('button', { class: 'btn primary', type: 'submit' }, '筛选'),
        h('button', { class: 'btn', type: 'button', onclick: resetFilters }, '清除筛选'));
      channelSelect.addEventListener('change', applyFilters);
      sizeSelect.addEventListener('change', applyFilters);
      controls.replaceChildren(form);
    }
    function resetFilters() {
      if (!current()) return;
      channel = ''; keyword = ''; page = 1;
      drawControls(); load();
    }
    function selectedColumns(columns, key) {
      if (!visible[key] || !customColumns[key]) {
        var width = root.clientWidth || window.innerWidth;
        visible[key] = columns.filter(function (column, index) {
          if (key === 'details') {
            if (width < 600) return ['author', 'likes', 'text'].indexOf(column.key) >= 0;
            if (width < 1000) return ['dt', 'channel', 'author', 'likes', 'text'].indexOf(column.key) >= 0;
          } else if (width < 600) return index < 3;
          return true;
        }).map(function (column) { return column.key; });
      }
      return columns.filter(function (column) { return visible[key].indexOf(column.key) >= 0; });
    }
    function columnSelector(columns, key) {
      var optionsHost = h('div', { class: 'cr-column-options' });
      var toggle = h('details', { class: 'cr-columns' },
        h('summary', {}, '显示列（' + visible[key].length + ' / ' + columns.length + '）'), optionsHost);
      columns.forEach(function (column) {
        var input = h('input', { type: 'checkbox', checked: visible[key].indexOf(column.key) >= 0, 'data-column': column.key });
        input.addEventListener('change', function () {
          if (!current()) return;
          if (!input.checked && visible[key].length === 1) { input.checked = true; return; }
          visible[key] = Array.from(optionsHost.querySelectorAll('input:checked')).map(function (item) { return item.dataset.column; });
          customColumns[key] = true;
          drawTable(true);
        });
        optionsHost.appendChild(h('label', {}, input, column.label));
      });
      return toggle;
    }
    function formatValue(row, column) {
      var value = row[column.key];
      if (value == null || value === '') return '—';
      if (column.percent || column.decimal) {
        return Number(value).toLocaleString('zh-CN', { maximumFractionDigits: 1 }) + (column.percent ? '%' : '');
      }
      return column.numeric ? opts.fmtNumber(value) : String(value);
    }
    function drawTable(keepSelector) {
      if (!current() || !data) return;
      var isDetails = tab === 'details', key = isDetails ? 'details' : dimension.key;
      var allColumns = isDetails ? COLUMNS : dimension.columns;
      var columns = selectedColumns(allColumns, key);
      if (isDetails) columns = columns.concat([{ key: 'detail', label: '详情', action: true }]);
      var rows = isDetails ? data.items : opts.sortRows(data.statistics[dimension.key] || [], allColumns, statsOrder);
      var sort = isDetails ? order : statsOrder;
      var table = h('table', { class: 'cr-table db-table', 'aria-label': isDetails ? '本次采集明细' : dimension.label });
      var head = h('tr');
      columns.forEach(function (column) {
        var ascending = sort.order === column.key && sort.asc;
        var active = sort.order === column.key;
        var th = h('th', { class: column.numeric ? 'num' : '', scope: 'col',
          'aria-sort': active ? (ascending ? 'ascending' : 'descending') : 'none', title: column.label });
        if (column.action) th.textContent = column.label;
        else th.appendChild(h('button', { class: 'cr-sort', type: 'button', 'aria-label': '按' + column.label + '排序', onclick: function () {
          if (!current()) return;
          opts.cycleSort(sort, column.key);
          if (isDetails) { page = 1; load(); } else drawTable();
        } }, column.label + (active ? (ascending ? ' ↑' : ' ↓') : '')));
        head.appendChild(th);
      });
      table.appendChild(h('thead', {}, head));
      var body = h('tbody');
      rows.forEach(function (row) {
        var tr = h('tr', isDetails ? { 'data-row-id': row.row_id } : {});
        columns.forEach(function (column) {
          if (column.action) tr.appendChild(h('td', {}, h('button', { class: 'btn ghost mini', type: 'button',
            'aria-label': '查看' + text(row.author) + '的帖子详情', onclick: function () { showDetail(row.row_id); } }, '详情')));
          else {
            var value = formatValue(row, column);
            tr.appendChild(h('td', { class: column.numeric ? 'num' : '', title: value }, value));
          }
        });
        body.appendChild(tr);
      });
      table.appendChild(body);
      var selector = columnSelector(allColumns, key);
      if (keepSelector) selector.open = true;
      var footer = h('div', { class: 'cr-footer' });
      if (isDetails) {
        var paging = h('div', { class: 'pager' });
        opts.pager(paging, page, Math.max(1, data.pages), data.total, function (target) {
          if (!current()) return;
          page = target; load();
        });
        footer.appendChild(paging);
      } else footer.appendChild(h('span', { class: 'muted small' }, '本次完整结果 · ' + rows.length + ' 项'));
      tableHost.replaceChildren(selector, h('div', { class: 'table-wrap' }, table), footer);
      var signature = key + ':' + columns.map(function (column) { return column.key; }).join(',');
      if (!weights[signature]) weights[signature] = columns.map(function (column) {
        return column.key === 'text' ? 3 : column.key === 'author' || column.key === 'dt' ? 1.5 : column.action ? 0.8 : 1;
      });
      opts.columnTools(table, footer, columns, rows, weights[signature], { menuHost: root });
      if (!rows.length) {
        var emptyMessage = isDetails && (channel || keyword)
          ? '当前筛选没有匹配记录。可清除筛选查看本次全部明细。'
          : '本次采集没有可展示的' + (isDetails ? '明细' : '统计记录') + '，可调整采集条件后重新采集。';
        var emptyHost = h('div');
        status(emptyHost, emptyMessage, false);
        if (isDetails && (channel || keyword)) emptyHost.firstChild.appendChild(h('button', { class: 'btn', type: 'button', onclick: resetFilters }, '清除筛选'));
        tableHost.insertBefore(emptyHost, footer);
      }
    }
    function renderResult() {
      summary.replaceChildren(
        opts.statCard('本次原始记录', opts.fmtNumber(data.raw_total), '频道内记录逐条展示'),
        opts.statCard('去重帖子', opts.fmtNumber(data.unique_total), '本次按帖子 ID 去重'),
        opts.statCard('采集频道', opts.fmtNumber(data.channels.length), data.stopped ? '已停止，保留部分结果' : '本次快照'),
        opts.statCard('历史保存', data.saved ? '已保存' : '未保存', data.saved ? '本次快照可独立查看' : '本次快照仍可查看'));
      meta.textContent = text(data.nick) + ' · 采集时间 ' + text(data.captured_at)
        + ' · 快照剩余约 ' + Math.ceil(Math.max(0, Number(data.expires_in) || 0) / 60) + ' 分钟';
      note.textContent = data.note || '';
      updateTabs(); drawControls(); drawTable();
    }
    function load() {
      if (!current() || !resultId) return Promise.resolve();
      var token = ++serial, requestedId = resultId;
      hideDetail();
      status(tableHost, '正在读取本次结果…', false);
      var payload = { result_id: requestedId, channel: channel, keyword: keyword,
        page: page, page_size: pageSize, sort: order.order || 'dt', direction: order.order ? (order.asc ? 'asc' : 'desc') : 'desc' };
      return Promise.resolve().then(function () { return opts.post('/api/weibo-chaohua/result', payload); }).then(function (response) {
        if (!current() || token !== serial || resultId !== requestedId) return;
        if (!response || response.result_id !== requestedId || !Array.isArray(response.items)
            || !Array.isArray(response.channels) || !response.statistics) throw new Error('本次结果标识或格式不匹配，请重新采集');
        data = response;
        renderResult();
      }).catch(function (error) {
        if (!current() || token !== serial || resultId !== requestedId) return;
        data = null;
        summary.replaceChildren(); meta.textContent = ''; note.textContent = ''; scope.textContent = '';
        status(tableHost, '本次结果读取失败：' + errorText(error) + '。可重试；若快照已失效，请重新采集。', true, load);
      });
    }
    function showDetail(rowId) {
      if (!current() || !data || !ID.test(rowId || '')) return Promise.resolve();
      var token = ++detailSerial, requestedId = resultId;
      var section = h('section', { class: 'cr-detail', tabindex: -1, 'aria-label': '帖子完整详情' });
      detailHost.replaceChildren(section);
      status(section, '正在读取完整脱敏正文…', false);
      section.focus({ preventScroll: true });
      section.scrollIntoView({ block: 'nearest' });
      return Promise.resolve().then(function () {
        return opts.post('/api/weibo-chaohua/result/post', { result_id: requestedId, row_id: rowId });
      }).then(function (response) {
        if (!current() || token !== detailSerial || requestedId !== resultId) return;
        if (!response || response.result_id !== requestedId || !response.item || response.item.row_id !== rowId) {
          throw new Error('帖子与本次结果不匹配，请重新选择');
        }
        var item = response.item;
        var heading = h('div', { class: 'cr-detail-head' }, h('strong', {}, text(item.author) + ' · 帖子详情'),
          h('button', { class: 'btn', type: 'button', onclick: hideDetail }, '关闭详情'));
        var url = safeUrl(item.url);
        if (url) heading.insertBefore(h('a', { class: 'btn', href: url, target: '_blank', rel: 'noopener noreferrer', referrerpolicy: 'no-referrer' }, '打开微博原文'), heading.lastChild);
        var properties = h('dl');
        COLUMNS.filter(function (column) { return column.key !== 'text' && column.key !== 'author'; }).forEach(function (column) {
          properties.appendChild(h('dt', {}, column.label));
          properties.appendChild(h('dd', {}, formatValue(item, column)));
        });
        section.replaceChildren(heading, properties,
          h('div', { class: 'cr-fulltext' }, item.text || '该帖子没有正文。'));
      }).catch(function (error) {
        if (!current() || token !== detailSerial || requestedId !== resultId) return;
        status(section, '帖子详情读取失败：' + errorText(error), true, function () { showDetail(rowId); });
        section.appendChild(h('button', { class: 'btn', type: 'button', onclick: hideDetail }, '关闭详情'));
      });
    }
    function clear(message) {
      serial += 1; hideDetail(); resultId = ''; data = null;
      if (current()) status(root, typeof message === 'string' && message ? message : '尚无本次结果。完成采集后，可在这里筛选明细与查看统计。', false);
    }
    function show(id) {
      serial += 1; hideDetail();
      if (!current()) return Promise.resolve();
      if (typeof id !== 'string' || !ID.test(id)) { clear('本次快照不可用，请重新采集。'); return Promise.resolve(); }
      resultId = id; data = null; page = 1; pageSize = 50; channel = ''; keyword = ''; tab = 'details';
      order = { order: '', asc: true }; statsOrder = { order: '', asc: true };
      makeFrame();
      return load();
    }
    function resize() {
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(function () { if (current() && data) drawTable(); }, 100);
    }
    window.addEventListener('resize', resize);
    function destroy() {
      serial += 1; detailSerial += 1; alive = false; data = null; resultId = '';
      window.clearTimeout(resizeTimer); window.removeEventListener('resize', resize); root.remove();
    }
    clear();
    return { show: show, clear: clear, destroy: destroy };
  };
}());
