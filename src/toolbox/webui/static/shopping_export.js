(function () {
  'use strict';

  // All shopping platforms use this one persistent results surface. Platform
  // capabilities only determine action availability and the data rendered here.
  window.createShoppingResultsView = function (options) {
    var h = options.h;
    var outcome = {};
    var rows = [];
    var selected = options.selected || new Set();
    var activeId = '';
    var order = { order: '', asc: true };
    var page = 1;
    var pageSize = 200;
    var selectionLimit = 30;
    var resultId = '';
    var expiresAt = 0;
    var exporting = false;
    var exportFormat = 'excel';
    var invalid = false;
    var boxes = [];
    var displayRows = [];
    var pagerButtons = [];
    var renderedDetail = '';
    var columns = [
      { key: 'title', label: '商品', width: 42 },
      { key: '_price', label: '价格', width: 14 },
      { key: '_sales', label: '销量', width: 12 },
      { key: '_seller', label: '卖家 / 店铺', width: 18 },
      { key: '_status', label: '资料状态', width: 14 }
    ];
    var widths = columns.map(function (column) { return column.width; });
    var table = h('table', { class: 'db-table fg-table', 'aria-label': '购物解析结果', style: 'width:100%;table-layout:fixed' });
    var tableHost = h('div');
    var detailHost = h('div', { class: 'card', 'aria-label': '商品详情', style: 'flex:2 1 260px;min-width:0;margin:0' });
    var notice = h('div', { class: 'small', role: 'status', style: 'margin-top:6px;overflow-wrap:anywhere' });
    var selectionCount = h('span', { class: 'muted small', role: 'status', 'aria-live': 'polite' });
    var pagination = h('div', { class: 'toolbar', 'aria-label': '商品分页', style: 'justify-content:flex-end;margin-top:8px;flex-wrap:wrap' });
    var exportBtn = h('button', { class: 'btn', type: 'button', id: 'shopping-export-xlsx' }, '导出 Excel');
    var jsonExportBtn = h('button', { class: 'btn', type: 'button', id: 'shopping-json-export' }, '导出完整 JSON');
    var saveBtn = h('button', { class: 'btn primary', type: 'button', id: 'shopping-save' }, '入库');
    var allBtn = h('button', { class: 'btn mini', type: 'button', onclick: function () {
      if (allBtn.disabled) return;
      var visible = visibleRows();
      visible.forEach(function (item) { if (selected.size < selectionLimit) selected.add(item.item_id); });
      if (visible.some(function (item) { return !selected.has(item.item_id); })) {
        notice.textContent = '每次最多勾选 30 件，可先完成本批后继续勾选。';
      }
      draw(); sync();
    } }, '本页全选');
    var clearBtn = h('button', { class: 'btn mini', type: 'button', onclick: function () {
      if (clearBtn.disabled) return;
      selected.clear(); draw(); sync();
    } }, '清除勾选');
    var openBtn = h('button', { class: 'btn', type: 'button' }, '打开商品');
    var more = h('details', { style: 'margin-top:8px' },
      h('summary', { class: 'muted small', style: 'cursor:pointer' }, '列表操作'),
      h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' },
        allBtn, clearBtn, openBtn, jsonExportBtn, exportBtn,
        h('button', { class: 'btn mini', type: 'button', onclick: fit }, '自适应'),
        h('button', { class: 'btn mini', type: 'button', onclick: reset }, '重置')));
    var actions = h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' },
      selectionCount, h('span', { style: 'flex:1' }), saveBtn);
    var listHost = h('div', { style: 'flex:3 1 440px;min-width:0' },
      h('div', { class: 'row-title' }, '商品列表'), tableHost, pagination, actions, more, notice);
    var element = h('div', { 'aria-label': '购物共用结果区', style: 'display:flex;flex-wrap:wrap;align-items:stretch;gap:12px' }, listHost, detailHost);

    function taobao() { return outcome.platform === 'taobao' && outcome.kind === 'shop'; }
    function xianyu() { return outcome.platform === 'xianyu'; }
    function targetIds() {
      if (selected.size) return Array.from(selected);
      return activeId && visibleRows().some(function (row) { return row.item_id === activeId; }) ? [activeId] : [];
    }
    function allowed() { return !options.isAllowed || options.isAllowed(outcome.platform); }
    function canSelect() { return !!outcome.platform && (taobao() || xianyu()); }
    function selectable() { return canSelect() && allowed() && !invalid && (xianyu() || !!resultId); }
    function numberKey(value) {
      var match = String(value || '').replace(/,/g, '').match(/^(?:[¥￥]\s*)?(\d+(?:\.\d+)?)\s*([万亿kw]?)/i);
      if (!match) return null;
      var scale = { '万': 10000, '亿': 100000000, k: 1000, w: 10000 };
      return Number(match[1]) * (scale[(match[2] || '').toLowerCase()] || 1);
    }
    function safeLink(value) {
      try { var url = new URL(value); return /^(https?:)$/.test(url.protocol) && !url.username && !url.password ? url.href : ''; }
      catch (_error) { return ''; }
    }
    function decorate(item) {
      return Object.assign({}, item, {
        item_id: String(item.item_id || item.url || ''),
        _price: numberKey(item.price), _sales: numberKey(item.sales),
        _seller: item.seller || (outcome.shop || {}).name || '—',
        _status: item._status || (xianyu() ? (item.saved ? '已入库' : '待入库') : (taobao() ? '未开始' : '已解析')),
        _statusNote: item._statusNote || ''
      });
    }
    function visibleRows() {
      var visible = options.sortRows(rows, columns, order);
      return xianyu() && outcome.kind === 'search' ? visible : visible.slice((page - 1) * pageSize, page * pageSize);
    }
    function setWidths() {
      var total = widths.reduce(function (sum, value) { return sum + value; }, 0);
      var headers = table.querySelectorAll('thead th');
      headers.forEach(function (header, index) {
        header.style.width = index === 0 ? '36px' : 'calc((100% - 36px) * ' + (widths[index - 1] / total) + ')';
      });
    }
    function fit() {
      var context = document.createElement('canvas').getContext('2d');
      if (!context) return;
      context.font = getComputedStyle(table).font;
      widths = columns.map(function (column) {
        var longest = context.measureText(column.label).width;
        rows.forEach(function (item) {
          var value = column.key === '_price' ? item.price : (column.key === '_sales' ? item.sales : item[column.key]);
          longest = Math.max(longest, context.measureText(String(value || '')).width);
        });
        return Math.max(52, Math.min(360, longest + 24));
      });
      setWidths();
    }
    function reset() { widths = columns.map(function (column) { return column.width; }); setWidths(); }
    function drawDetail() {
      var item = rows.find(function (row) { return row.item_id === activeId; });
      displayRows.forEach(function (entry) {
        var active = entry.id === activeId;
        entry.row.setAttribute('aria-selected', String(active));
        entry.row.style.background = active ? 'var(--panel-2)' : '';
      });
      var detailKey = JSON.stringify([outcome.platform, item || null]);
      if (detailKey === renderedDetail) return;
      renderedDetail = detailKey;
      var lines = item ? [
        '标题：' + (item.title || '—'), '价格：' + (item.price || '—'),
        '销量：' + (item.sales || '—'), '卖家 / 店铺：' + item._seller,
        '地区：' + (item.location || '—'), '商品 ID：' + item.item_id,
        '商品状态：' + (item.status || '—'), '资料状态：' + item._status
      ] : ['获取后选中商品查看详情。'];
      if (item) {
        if (item._statusNote) lines.push('任务说明：' + item._statusNote);
        var imageLabel = item.image_scope === 'search' ? '搜索封面' : (item.image_scope === 'detail' ? '详情图片' : '当前预览');
        if (Array.isArray(item.images)) lines.push(imageLabel + '：' + (item.image_count || item.images.length) + ' 张');
        if (item.image_scope === 'search') lines.push('完整图片数量将在入库时获取');
        lines.push('', '商品描述', item.description || '本次解析未提供详细描述。');
      }
      var imageHost = h('div', { 'aria-label': '商品主图', style: 'min-height:150px;display:flex;align-items:center;justify-content:center;margin-top:12px;padding:8px;background:var(--panel-2);border:1px solid var(--border);border-radius:8px' });
      var firstImage = item && Array.isArray(item.images) ? item.images[0] : '';
      if (item && xianyu() && firstImage) {
        var previewUrl = '/api/tools/shopping/xianyu/preview?item_id=' + encodeURIComponent(item.item_id)
          + '&image_url=' + encodeURIComponent(firstImage);
        var picture = h('img', { alt: item.title || '商品主图', src: options.withToken ? options.withToken(previewUrl) : previewUrl,
          referrerpolicy: 'no-referrer', loading: 'lazy', style: 'display:block;max-width:100%;max-height:280px;object-fit:contain' });
        picture.addEventListener('error', function () {
          imageHost.replaceChildren(h('span', { class: 'muted small' }, '图片预览失败，可打开商品查看原图。'));
        });
        imageHost.appendChild(picture);
      } else imageHost.appendChild(h('span', { class: 'muted small' },
        item && item.image ? '图片已归档，可在下方商品目录预览。' : (item ? '当前结果未提供可预览的主图。' : '获取后显示商品主图。')));
      var link = item ? safeLink(item.url) : '';
      openBtn.hidden = !link;
      openBtn.onclick = function () { if (link) window.open(link, '_blank', 'noopener,noreferrer'); };
      detailHost.replaceChildren(h('div', { class: 'row-title' }, '商品详情'),
        h('div', { style: 'white-space:pre-wrap;overflow-wrap:anywhere;margin-top:10px;max-height:340px;overflow:auto' }, lines.join('\n')),
        imageHost);
    }
    function draw() {
      boxes = []; displayRows = [];
      var head = h('tr', null, h('th', { 'aria-label': '选择商品', style: 'width:36px;padding:8px' }));
      columns.forEach(function (column) {
        var active = order.order === column.key;
        function change() { options.cycleSort(order, column.key); page = 1; draw(); sync(); }
        var header = h('th', { class: 'sortable', tabindex: '0',
          'aria-sort': active ? (order.asc ? 'ascending' : 'descending') : 'none', onclick: change },
          column.label + (active ? (order.asc ? ' ↑' : ' ↓') : ''));
        header.addEventListener('keydown', function (event) {
          if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); change(); }
        });
        head.appendChild(header);
      });
      var body = h('tbody');
      visibleRows().forEach(function (item) {
        var tr = h('tr', { tabindex: '0', 'aria-selected': 'false' });
        var box = h('input', { type: 'checkbox', checked: selected.has(item.item_id), 'aria-label': '选择商品 ' + item.item_id,
          onchange: function () {
            if (options.isBusy() || !selectable()) { box.checked = selected.has(item.item_id); return; }
            if (box.checked && selected.size >= selectionLimit && !selected.has(item.item_id)) {
              box.checked = false; notice.textContent = '每次最多勾选 30 件，可先完成本批后继续勾选。'; return;
            }
            if (box.checked) selected.add(item.item_id); else selected.delete(item.item_id);
            sync();
          } });
        boxes.push({ box: box, id: item.item_id });
        tr.appendChild(h('td', { style: 'padding:8px' }, box));
        [item.title, item.price, item.sales, item._seller, item._status].forEach(function (value, index) {
          tr.appendChild(h('td', { title: index === 4 ? item._statusNote || value || '' : value || '',
            style: 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap' }, value || '—'));
        });
        function selectItem() { activeId = item.item_id; drawDetail(); sync(); }
        tr.addEventListener('click', function (event) { if (!event.target.closest('input, a, button')) selectItem(); });
        tr.addEventListener('keydown', function (event) {
          if (event.target === tr && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); selectItem(); }
        });
        displayRows.push({ id: item.item_id, row: tr }); body.appendChild(tr);
      });
      table.replaceChildren(h('thead', null, head), body);
      tableHost.replaceChildren(rows.length ? h('div', { class: 'table-wrap', style: 'max-width:100%;overflow:hidden' }, table)
        : h('div', { class: 'empty' }, outcome.platform ? '本页没有匹配商品，可返回上一页或重新解析。' : '输入链接或关键词后点「获取」'));
      setWidths(); drawPagination(); drawDetail();
    }
    function drawPagination() {
      pagerButtons = [];
      var external = xianyu() && outcome.kind === 'search' && options.pagination ? options.pagination() : null;
      var current = external ? external.page : page;
      var pages = external ? external.pages : Math.max(1, Math.ceil(rows.length / pageSize));
      var hasNext = external ? external.has_more : current < pages;
      pagination.style.display = current > 1 || hasNext ? '' : 'none';
      pagination.replaceChildren(h('span', { class: 'muted small' },
        '第 ' + current + (pages ? ' / ' + pages : '') + ' 页 · ' + (external ? '本页 ' : '共 ') + rows.length + ' 件'));
      [['首页', 1, current > 1], ['上一页', current - 1, current > 1],
        ['下一页', current + 1, hasNext], ['末页', pages, !!pages && current < pages]].forEach(function (entry) {
        var button = h('button', { class: 'btn mini', type: 'button', disabled: true, onclick: function () {
          if (button.disabled) return;
          if (external) options.onPage(entry[1]); else { page = entry[1]; draw(); sync(); }
        } }, entry[0]);
        if (external && !pages && entry[0] === '末页') button.title = '当前来源未提供总页数，请使用下一页。';
        pagerButtons.push({ button: button, available: entry[2] }); pagination.appendChild(button);
      });
    }
    function sync() {
      if (resultId && expiresAt && Date.now() >= expiresAt) {
        resultId = ''; notice.textContent = '解析结果已过期，请重新解析后导出。';
      }
      var busy = options.isBusy();
      var targets = targetIds();
      more.hidden = !rows.length;
      allBtn.hidden = clearBtn.hidden = !canSelect();
      actions.style.display = canSelect() && (rows.length || selected.size) ? '' : 'none';
      jsonExportBtn.hidden = !taobao();
      exportBtn.hidden = outcome.platform !== 'douyin' && outcome.platform !== 'bili';
      var exportable = taobao() || outcome.platform === 'douyin' || outcome.platform === 'bili';
      exportBtn.disabled = busy || !allowed() || invalid || !exportable || !resultId || !rows.length || (taobao() && !targets.length);
      exportBtn.textContent = exporting && exportFormat === 'excel' ? '导出中…' : '导出 Excel';
      exportBtn.title = taobao() ? '保存勾选或当前商品的详情、图片和 Excel，最多 30 件。'
        : (exportable ? '导出本次全部商品，不重新请求平台。' : '当前结果未提供 Excel 导出；已归档文件可从下方商品目录下载。');
      jsonExportBtn.disabled = busy || !allowed() || invalid || !taobao() || !resultId || !targets.length;
      jsonExportBtn.textContent = exporting && exportFormat === 'json' ? '导出 JSON 中…' : '导出完整 JSON';
      jsonExportBtn.title = taobao() ? '下载勾选或当前商品的详情 JSON，最多 30 件。' : '当前结果未提供完整 JSON 导出，可浏览下方已归档资料。';
      saveBtn.disabled = busy || !selectable() || !targets.length;
      saveBtn.title = taobao() ? exportBtn.title : '保存勾选或当前商品的资料与图片，最多 30 件。';
      allBtn.disabled = busy || !selectable() || !rows.length || (taobao() && rows.length > selectionLimit);
      allBtn.title = canSelect() ? '每次最多勾选 30 件；其它已访问页的勾选保留。' : '当前平台按本次全部结果导出，无需勾选。';
      clearBtn.disabled = busy || !selected.size;
      selectionCount.textContent = selected.size ? '已勾选 ' + selected.size + ' / 30 件' : '当前商品';
      boxes.forEach(function (entry) { entry.box.checked = selected.has(entry.id); entry.box.disabled = busy || !selectable() || !entry.id; });
      pagerButtons.forEach(function (entry) { entry.button.disabled = busy || !allowed() || invalid || !entry.available; });
    }
    function invalidate(message) {
      invalid = true; resultId = '';
      notice.textContent = message || '输入或平台范围已变化，请重新解析后继续操作。'; sync();
    }
    function setOutcome(value, preserve) {
      outcome = value || {}; invalid = false; page = 1; more.open = false;
      if (!preserve) { selected.clear(); activeId = ''; order = { order: '', asc: true }; }
      rows = (outcome.items || []).map(decorate);
      if (!rows.some(function (item) { return item.item_id === activeId; })) activeId = rows.length ? rows[0].item_id : '';
      resultId = taobao() ? (outcome.taobao_available ? outcome.taobao_result_id || '' : '')
        : (outcome.export_available ? outcome.export_result_id || '' : '');
      expiresAt = resultId ? Date.now() + (Number(taobao() ? outcome.taobao_expires_in : outcome.expires_in) || 1800) * 1000 : 0;
      notice.textContent = outcome.selection_note || outcome.taobao_message || outcome.export_message || outcome.note || '';
      draw(); sync();
    }
    function showBatchResult(result) {
      var labels = { completed: '已完成', failed: '失败', skipped: '已跳过' };
      var updates = new Map((result.rows || []).map(function (item) { return [String(item.item_id), item]; }));
      rows.forEach(function (item) {
        var update = updates.get(item.item_id);
        if (update) { item._status = labels[update.status] || '未开始'; item._statusNote = update.message || item._status; }
      });
      draw();
    }
    function submitExport(format) {
      sync(); var button = format === 'json' ? jsonExportBtn : exportBtn; if (button.disabled) return;
      var ids = targetIds();
      var confirmText = taobao()
        ? '将 ' + ids.length + ' 件淘宝商品的详情、图片和 Excel 入库？\n\n结果保存到「淘宝商品」目录，浏览器可下载 ZIP。取消将在当前请求结束后停止后续商品，已完成文件保留。'
        : '导出本次解析的 ' + rows.length + ' 件商品为 Excel？\n\n使用本次完整解析结果，不重新抓取商品。';
      if (format === 'json') confirmText = '抓取所选 ' + ids.length + ' 件淘宝商品的完整详情并导出 JSON？\n\n作为浏览器附件下载，保留公开图片链接，不下载图片文件。取消将在当前请求结束后停止后续商品。';
      if (!window.confirm(confirmText)) return;
      exporting = true; exportFormat = format; options.setBusy(true); notice.textContent = '导出任务提交中…'; sync();
      var payload = { result_id: resultId }; if (taobao()) payload.item_ids = ids;
      var endpoint = taobao() ? (format === 'json' ? '/api/tools/shopping/taobao/export-json' : '/api/tools/shopping/taobao/export') : '/api/tools/shopping/export';
      options.post(endpoint, payload).then(function (response) {
        options.watchJob(options.jobHost, response.job, function (job) {
          var result = job.result || {}; notice.textContent = result.message || result.summary || '已生成，点击「下载结果」保存。';
        }, { cancelable: true, indeterminate: true, clearPollErrorOnSuccess: true,
          onSettled: function (job) {
            exporting = false; options.setBusy(false);
            if (taobao() && job.result) {
              showBatchResult(job.result);
              if (exportFormat === 'excel' && job.result.succeeded && options.onExported) options.onExported();
            }
            if (job.status === 'error') notice.textContent = '导出失败：' + (job.error || '请重试');
            if (job.status === 'cancelled') notice.textContent = (job.result || {}).message || '已取消导出，可使用本次结果重试。';
            sync();
          }, onPollError: function (_error, retry) { setTimeout(retry, 1000); } });
      }).catch(function (error) { exporting = false; options.setBusy(false); notice.textContent = '导出失败：' + error.message; sync(); });
    }
    exportBtn.addEventListener('click', function () { submitExport('excel'); });
    jsonExportBtn.addEventListener('click', function () { submitExport('json'); });
    saveBtn.addEventListener('click', function () {
      sync(); if (saveBtn.disabled) return;
      if (taobao()) { submitExport('excel'); return; }
      if (!xianyu() || !options.onSave) return;
      var ids = targetIds();
      var available = options.allRows ? options.allRows() : rows;
      var items = available.filter(function (item) { return ids.includes(String(item.item_id || item.url)); });
      if (!items.length || !window.confirm('入库并下载 ' + items.length + ' 件闲鱼商品？\n\n将保存商品资料与图片到「闲鱼商品」目录，相同商品按编号去重。')) return;
      options.onSave(items);
    });
    table.addEventListener('contextmenu', function (event) {
      if (!event.target.closest('th')) return; event.preventDefault();
      var old = tableHost.querySelector('[role="menu"]'); if (old) old.remove();
      var menu = h('div', { class: 'fg-column-menu', role: 'menu' });
      [['列宽自适应', fit], ['重置列宽', reset]].forEach(function (action) {
        menu.appendChild(h('button', { class: 'btn', type: 'button', role: 'menuitem', onclick: function () { action[1](); menu.remove(); } }, action[0]));
      });
      menu.style.left = Math.max(8, Math.min(event.clientX, innerWidth - 180)) + 'px';
      menu.style.top = Math.max(8, Math.min(event.clientY, innerHeight - 90)) + 'px';
      tableHost.appendChild(menu); menu.firstChild.focus();
      menu.addEventListener('keydown', function (keyEvent) { if (keyEvent.key === 'Escape') menu.remove(); });
      menu.addEventListener('focusout', function (focusEvent) {
        if (!menu.contains(focusEvent.relatedTarget)) setTimeout(function () { if (menu.isConnected && !menu.contains(document.activeElement)) menu.remove(); }, 0);
      });
    });
    setOutcome(options.outcome);
    return { element: element, sync: sync, invalidate: invalidate, setOutcome: setOutcome };
  };
})();
