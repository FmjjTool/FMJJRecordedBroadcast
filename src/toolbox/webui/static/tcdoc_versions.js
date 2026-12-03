(function () {
  'use strict';

  // Same immutable document versions as desktop; only the preview lives here.
  window.renderTcdocVersions = function (host, helpers, options) {
    var h = helpers.h, api = helpers.api, withToken = helpers.withToken;
    var cycleSort = helpers.cycleSort, tableRequest = 0, bodyRequest = 0, controllers = [];
    var docKey = options.doc_key, request = 0, versions = [], opened = null, busy = false;
    var INDEX_LIMIT = 200, MAX_INDEX_ROWS = 20000, MAX_INDEX_UNITS = 16 * 1024 * 1024;
    var BODY_LIMIT = 65536, MAX_BODY_CHARS = 16 * 1024 * 1024, MAX_BODY_UNITS = 32 * 1024 * 1024;
    var MAX_IMAGES = 200, STAMP = /^[0-9a-f]{64}$/;
    var page = 1, order = { order: '', asc: true }, widths = [];
    var search = h('input', { class: 'input', type: 'search',
      placeholder: '按采集时间或版本号搜索', 'aria-label': '搜索采集版本' });
    var select = h('select', { class: 'select', style: 'flex:1;min-width:160px;max-width:100%',
      'aria-label': '采集版本' });
    var open = h('button', { class: 'btn primary', type: 'button', disabled: true,
      style: 'margin-left:auto' }, '打开版本');
    var refresh = h('button', { class: 'btn', type: 'button' }, '刷新');
    var latest = h('button', { class: 'btn', type: 'button' }, '返回最新');
    var note = h('div', { class: 'small', style: 'margin:8px 0;overflow-wrap:anywhere',
      role: 'status' });
    var progress = h('progress', { max: 1, value: 0, 'aria-label': '读取采集版本进度',
      style: 'width:100%;display:none' });
    var content = h('div');
    host.replaceChildren(h('div', { class: 'card' },
      h('div', { class: 'toolbar', style: 'flex-wrap:wrap' },
        h('span', null, '采集版本'), search, select, refresh, latest, open), note, progress, content));

    function active(serial) { return host.isConnected && serial === request; }
    function sameView(serial, view) { return active(serial) && opened === view; }
    function integer(value, low, high) {
      return Number.isSafeInteger(value) && value >= low && value <= high;
    }
    function invalid() { return new Error('历史内容校验失败，请刷新后重试'); }
    function envelope(value, operation, versionId, stamp) {
      if (!value || value.schema !== 2 || value.permission !== 'local-read-v1'
          || value.operation !== operation || value.storage_mode !== 'legacy-unbound'
          || value.doc_key !== docKey || !/^[0-9a-f]{32}$/.test(value.request_id || '')
          || !value.result || typeof value.result !== 'object' || Array.isArray(value.result)) throw invalid();
      var result = value.result;
      if (versionId && (!result.meta || result.meta.version_id !== versionId
          || !STAMP.test(result.package_stamp || '') || stamp && result.package_stamp !== stamp)) throw invalid();
      return result;
    }
    function read(url) {
      var controller = typeof AbortController === 'function' ? new AbortController() : null;
      if (controller) controllers.push(controller);
      return api(url, controller ? { signal: controller.signal } : {}).finally(function () {
        if (controller) controllers = controllers.filter(function (item) { return item !== controller; });
      });
    }
    function stopReads() {
      ++tableRequest; ++bodyRequest;
      var pending = controllers; controllers = [];
      pending.forEach(function (controller) { controller.abort(); });
      // Aborting HTTP stops this view, not the native request already running.
      // Every server-side local read retains its own bounded native deadline.
    }
    function characterCount(text) {
      var count = 0;
      for (var i = 0; i < text.length; i++, count++) {
        var code = text.charCodeAt(i);
        if (code >= 0xd800 && code <= 0xdbff) {
          var next = text.charCodeAt(++i);
          if (!(next >= 0xdc00 && next <= 0xdfff)) throw invalid();
        } else if (code >= 0xdc00 && code <= 0xdfff) throw invalid();
      }
      return count;
    }
    function imageUrl(assetId, view) {
      return withToken('/api/tcdoc/versions/image?doc_key=' + encodeURIComponent(docKey)
        + '&version_id=' + encodeURIComponent(view.meta.version_id)
        + '&asset_id=' + encodeURIComponent(assetId)
        + '&expected_stamp=' + encodeURIComponent(view.package_stamp));
    }
    function imageList(images, view) {
      var box = h('div');
      if ((images || []).length > MAX_IMAGES) {
        box.appendChild(h('p', { class: 'small' }, '图片超过单次预览上限，请选择更小范围'));
        return box;
      }
      (images || []).forEach(function (item) {
        var caption = item.name || item.field || '留存图片';
        if (!item.asset_id || item.status !== 'downloaded') {
          box.appendChild(h('p', { class: 'muted small' }, caption + '：该次采集未留存图片'));
          return;
        }
        var url = imageUrl(item.asset_id, view);
        var img = h('img', { src: url, alt: caption, loading: 'lazy',
          width: item.width || 640, height: item.height || 360,
          style: 'display:block;max-width:100%;height:auto;max-height:600px;object-fit:contain' });
        img.addEventListener('error', function () {
          img.replaceWith(h('p', { class: 'small' }, caption + '：读取失败，请重新打开版本'));
        }, { once: true });
        box.appendChild(h('div', { style: 'margin:8px 0' },
          h('a', { href: url, target: '_blank', rel: 'noopener noreferrer' }, caption + ' · 打开图片'), img));
      });
      return box;
    }
    function drawTable(sheet, area) {
      var serial = ++tableRequest, view = opened, viewSerial = request;
      var versionId = view.meta.version_id, stamp = view.package_stamp;
      area.replaceChildren(h('p', { class: 'small', role: 'status' }, '正在读取历史表格…'));
      read('/api/tcdoc/versions/rows?doc_key=' + encodeURIComponent(docKey)
        + '&version_id=' + encodeURIComponent(versionId) + '&tab_id=' + encodeURIComponent(sheet.tab_id)
        + '&expected_stamp=' + encodeURIComponent(stamp) + '&page=' + page + '&page_size=200'
        + '&sort_column=' + encodeURIComponent(order.order)
        + '&direction=' + (order.order === '' ? '' : order.asc ? 'asc' : 'desc')).then(function (value) {
      if (!area.isConnected || serial !== tableRequest || !sameView(viewSerial, view)) return;
      var result = envelope(value, 'local_version_table_page', versionId, stamp);
      if (!result.sheet || result.sheet.tab_id !== sheet.tab_id || !Array.isArray(result.rows)
          || !integer(result.total, 0, 1000000) || result.page_size !== 200
          || result.pages !== Math.max(1, Math.ceil(result.total / 200))
          || !integer(result.page, 1, result.pages) || result.rows.length > 200) throw invalid();
      var columns = (result.sheet.columns || []).map(function (column) {
        return typeof column === 'string' ? column : column.name;
      }).filter(Boolean);
      var rows = result.rows, pages = result.pages;
      page = result.page;
      var head = h('tr'), body = h('tbody'), pictures = h('div');
      ['行号'].concat(columns).forEach(function (name, i) {
        var key = String(i);
        var cell = h('th', { tabIndex: 0, class: 'sortable', role: 'columnheader',
          'aria-sort': order.order === key ? (order.asc ? 'ascending' : 'descending') : 'none' },
          name + (order.order === key ? (order.asc ? ' ↑' : ' ↓') : ''));
        function change() { cycleSort(order, key); page = 1; drawTable(sheet, area); }
        cell.addEventListener('click', change);
        cell.addEventListener('keydown', function (event) {
          if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); change(); }
        });
        head.appendChild(cell);
      });
      rows.forEach(function (original) {
        var row = h('tr', null, h('td', null, original.row_no));
        columns.forEach(function (name) {
          var value = (original.values || {})[name];
          var text = value == null ? '' : typeof value === 'object' ? JSON.stringify(value) : String(value);
          row.appendChild(h('td', { class: 'ellipsis', title: text }, text));
        });
        row.tabIndex = 0;
        function showImages() {
          if (!sameView(viewSerial, view) || serial !== tableRequest) return;
          pictures.replaceChildren(h('div', { class: 'small' }, '第 ' + original.row_no + ' 行 · 留存图片'),
            imageList(original.images || [], view));
        }
        row.addEventListener('dblclick', showImages);
        row.addEventListener('keydown', function (event) { if (event.key === 'Enter') showImages(); });
        body.appendChild(row);
      });
      var pager = h('div', { class: 'col-pager' });
      [['首页', 1], ['上一页', page - 1], ['下一页', page + 1], ['末页', pages]].forEach(function (item, index) {
        if (index === 2) pager.appendChild(h('span', { class: 'small' }, '第 ' + page + ' / ' + pages + ' 页 · 共 ' + result.total + ' 条'));
        var button = h('button', { class: 'btn mini', type: 'button',
          disabled: item[1] < 1 || item[1] > pages || item[1] === page }, item[0]);
        button.addEventListener('click', function () { page = item[1]; drawTable(sheet, area); });
        pager.appendChild(button);
      });
      var table = h('table', { class: 'db-table', style: 'width:100%;min-width:0;table-layout:fixed' },
        h('thead', null, head), body);
      var widthBar = h('div', { class: 'toolbar', style: 'margin-top:8px;justify-content:flex-end' });
      area.replaceChildren(h('div', { class: 'small muted', style: 'margin:8px 0' },
        '只读历史 · 表头可排序 · 双击行或按 Enter 查看该行留存图片'),
      result.total ? h('div', { class: 'table-wrap', style: 'max-height:55vh;overflow:auto' }, table)
        : h('p', { class: 'muted small' }, '此版本的工作表没有记录，可切换其他工作表'),
      widthBar, pager, pictures);
      if (result.total) {
        var widthColumns = [{ key: 'row_no', label: '行号' }].concat(columns.map(function (column) {
          return { key: column, label: column };
        }));
        var widthRows = rows.map(function (row) {
          return Object.assign({ row_no: row.row_no }, row.values || {});
        });
        helpers.columnTools(table, widthBar, widthColumns, widthRows, widths,
          { allowHorizontalScroll: true, menuHost: area });
      }
      }).catch(function (error) {
        if (!area.isConnected || serial !== tableRequest || !sameView(viewSerial, view)) return;
        var retry = h('button', { class: 'btn', type: 'button' }, '重试');
        retry.addEventListener('click', function () { drawTable(sheet, area); });
        area.replaceChildren(h('p', null, '读取历史表格失败：' + error.message), retry);
      });
    }
    function draw() {
      var view = opened, viewSerial = request;
      content.replaceChildren();
      var sheets = view.sheets, pages = view.pages;
      if (view.meta.source === 'tables') {
        sheets = sheets.filter(function (sheet) { return !sheet.skipped; });
        if (!sheets.length) { content.appendChild(h('p', null, '此版本没有可展示的工作表，请选择其他版本')); return; }
        var sheetSelect = h('select', { class: 'select', 'aria-label': '历史工作表' });
        sheets.forEach(function (sheet, index) {
          sheetSelect.appendChild(h('option', { value: String(index) }, sheet.tab_name || sheet.tab_id));
        });
        var table = h('div');
        sheetSelect.addEventListener('change', function () {
          page = 1; order = { order: '', asc: true }; widths = [];
          drawTable(sheets[Number(sheetSelect.value)], table);
        });
        content.appendChild(h('div', { class: 'toolbar' }, h('span', null, '工作表'), sheetSelect));
        content.appendChild(table);
        drawTable(sheets[0], table);
      } else {
        var pageSelect = h('select', { class: 'select', 'aria-label': '历史页面' }, h('option', { value: '' }, '全部'));
        pages.forEach(function (item, index) {
          pageSelect.appendChild(h('option', { value: String(index) }, item.title || item.id));
        });
        var body = h('div');
        async function showPages() {
          stopReads();
          var serial = bodyRequest;
          body.replaceChildren();
          var selected = pageSelect.value === '' ? pages : [pages[Number(pageSelect.value)]];
          if (!selected.length) {
            body.appendChild(h('p', null, '此版本未采集到正文，请选择其他版本')); return;
          }
          var status = h('p', { class: 'small', role: 'status' }, '正在读取历史正文…');
          var meter = h('progress', { max: 1, value: 0, style: 'width:100%', 'aria-label': '读取历史正文进度' });
          body.appendChild(status); body.appendChild(meter);
          var total = 0, count = 0, displayed = 0, units = 0;
          function current() { return serial === bodyRequest && sameView(viewSerial, view) && body.isConnected; }
          try {
            selected.forEach(function (item) {
              if (!item || !integer(item.total_chars, 0, 128 * 1024 * 1024)
                  || typeof item.id !== 'string' || !Array.isArray(item.images)) throw invalid();
              total += item.total_chars; count += item.images.length;
            });
            if (total > MAX_BODY_CHARS || count > MAX_IMAGES)
              throw new Error('所选正文超过单次预览上限，请在「页面」中选择单篇查看');
            meter.max = Math.max(1, total);
            for (var i = 0; i < selected.length; i++) {
              if (!current()) return;
              var item = selected[i], offset = 0, complete = false;
              var text = h('div', { style: 'white-space:pre-wrap;overflow-wrap:anywhere;margin:8px 0' });
              body.appendChild(h('section', { style: 'margin:12px 0' },
                h('div', { class: 'row-title' }, item.title || item.id), text, imageList(item.images, view)));
              while (!complete) {
                if (!current()) return;
                var value = await read('/api/tcdoc/versions/body?doc_key=' + encodeURIComponent(docKey)
                  + '&version_id=' + encodeURIComponent(view.meta.version_id)
                  + '&page_id=' + encodeURIComponent(item.id) + '&expected_stamp=' + encodeURIComponent(view.package_stamp)
                  + '&offset=' + offset + '&limit=' + BODY_LIMIT);
                if (!current()) return;
                var result = envelope(value, 'local_version_body_chunk', view.meta.version_id, view.package_stamp);
                if (!result.page || result.page.id !== item.id || result.total_chars !== item.total_chars
                    || result.page.total_chars !== item.total_chars || result.offset !== offset
                    || typeof result.text !== 'string' || typeof result.complete !== 'boolean') throw invalid();
                var length = characterCount(result.text);
                if (length !== Math.min(BODY_LIMIT, item.total_chars - offset)
                    || result.next_offset !== offset + length
                    || result.complete !== (result.next_offset === item.total_chars)) throw invalid();
                if (units + result.text.length > MAX_BODY_UNITS || displayed + length > MAX_BODY_CHARS)
                  throw new Error('所选正文超过单次预览上限，请在「页面」中选择单篇查看');
                text.appendChild(document.createTextNode(result.text));
                units += result.text.length; displayed += length;
                offset = result.next_offset; complete = result.complete;
                meter.value = displayed;
                status.textContent = '正在读取历史正文 · 第 ' + (i + 1) + ' / ' + selected.length
                  + ' 篇 · 已显示 ' + displayed + ' / ' + total + ' 字';
              }
            }
            if (!current()) return;
            meter.value = Math.max(1, total);
            status.textContent = '正文已完整显示 · ' + selected.length + ' 篇 · ' + displayed + ' 字';
          } catch (error) {
            if (!current()) return;
            status.textContent = '历史正文未完整显示（已显示 ' + displayed + ' 字）：' + error.message;
            var retry = h('button', { class: 'btn', type: 'button' }, '重试');
            retry.addEventListener('click', showPages);
            body.insertBefore(retry, meter.nextSibling);
          }
        }
        pageSelect.addEventListener('change', showPages);
        content.appendChild(h('div', { class: 'toolbar' }, h('span', null, '页面'), pageSelect));
        content.appendChild(body); showPages();
      }
    }
    function filter() {
      var keep = select.value, query = search.value.trim().toLowerCase();
      select.replaceChildren();
      versions.filter(function (item) { return item.label.toLowerCase().includes(query); }).forEach(function (item) {
        select.appendChild(h('option', { value: item.version_id,
          title: item.label }, item.label + (item.source === 'tables' ? ' · 表格' : ' · 正文')
          + (item.complete ? '' : ' · 部分采集')));
      });
      if (Array.from(select.options).some(function (item) { return item.value === keep; })) select.value = keep;
      select.disabled = busy || !select.options.length; open.disabled = busy || !select.options.length;
      select.title = select.selectedOptions.length ? select.selectedOptions[0].textContent : '';
    }
    async function load() {
      var serial = ++request;
      stopReads(); opened = null; versions = []; content.replaceChildren();
      busy = true; search.disabled = true; filter();
      refresh.disabled = true; progress.style.display = ''; progress.value = 0; progress.max = 1;
      note.textContent = '正在读取采集版本…';
      try {
        var rows = [], offset = 0, stamp = '', total = null, invalidCount = null, units = 0, seen = new Set();
        while (true) {
          if (!active(serial)) return;
          var value = await read('/api/tcdoc/versions?doc_key=' + encodeURIComponent(docKey)
            + '&offset=' + offset + '&limit=' + INDEX_LIMIT + '&expected_index=' + encodeURIComponent(stamp));
          if (!active(serial)) return;
          var data = envelope(value, 'local_version_index');
          if (!STAMP.test(data.index_stamp || '') || stamp && data.index_stamp !== stamp
              || data.offset !== offset || data.limit !== INDEX_LIMIT || !Array.isArray(data.rows)
              || !integer(data.total, 0, MAX_INDEX_ROWS) || !integer(data.invalid_count, 0, MAX_INDEX_ROWS)
              || total !== null && data.total !== total || invalidCount !== null && data.invalid_count !== invalidCount
              || data.rows.length !== Math.min(INDEX_LIMIT, data.total - offset)
              || data.next_offset !== (offset + data.rows.length < data.total ? offset + data.rows.length : -1)) throw invalid();
          stamp = data.index_stamp; total = data.total; invalidCount = data.invalid_count;
          data.rows.forEach(function (item) {
            if (!item || typeof item.version_id !== 'string' || typeof item.label !== 'string'
                || !['tables', 'body'].includes(item.source) || typeof item.complete !== 'boolean'
                || seen.has(item.version_id) || rows.length && rows[rows.length - 1].version_id <= item.version_id) throw invalid();
            units += JSON.stringify(item).length;
            if (rows.length >= MAX_INDEX_ROWS || units > MAX_INDEX_UNITS)
              throw new Error('版本清单超过单次预览上限，未加载不完整的搜索结果');
            seen.add(item.version_id); rows.push(item);
          });
          progress.max = Math.max(1, total); progress.value = rows.length;
          note.textContent = '正在读取采集版本 · ' + rows.length + ' / ' + total + ' 个';
          if (data.next_offset === -1) break;
          offset = data.next_offset;
        }
        versions = rows;
        note.textContent = versions.length ? '共 ' + versions.length + ' 个版本，请选择后点「打开版本」。历史内容只读，未绑定当前账户。'
          : '还没有采集版本，请先同步表格或抓取正文；此前的旧内容无法补建。';
        if (invalidCount) note.textContent += ' · 已排除 ' + invalidCount + ' 个不可用版本';
      } catch (error) {
        if (!active(serial)) return;
        versions = []; note.textContent = '读取采集版本未完成：' + error.message + '，请点「刷新」重试';
      } finally {
        if (active(serial)) {
          busy = false; search.disabled = false; refresh.disabled = false; progress.style.display = 'none'; filter();
        }
      }
    }
    open.addEventListener('click', function () {
      if (!select.value) return;
      var versionId = select.value, serial = ++request;
      stopReads(); opened = null; progress.style.display = 'none';
      busy = true; search.disabled = true;
      open.disabled = true; refresh.disabled = true; select.disabled = true;
      content.replaceChildren(); note.textContent = '正在打开采集版本…';
      read('/api/tcdoc/versions/open?doc_key=' + encodeURIComponent(docKey)
        + '&version_id=' + encodeURIComponent(versionId) + '&expected_stamp=').then(function (value) {
        if (!active(serial)) return;
        var data = envelope(value, 'local_version_open', versionId);
        if (!Array.isArray(data.sheets) || !Array.isArray(data.pages)
            || !['tables', 'body'].includes(data.meta.source)) throw invalid();
        opened = data; page = 1; order = { order: '', asc: true }; widths = [];
        note.textContent = '当前打开：' + opened.meta.label + ' · 只读历史 · 未绑定当前账户'
          + (opened.meta.complete ? '' : ' · 部分采集，含保留的旧内容')
          + (opened.meta.missing_images ? ' · 未留存图片 ' + opened.meta.missing_images + ' 张' : '');
        draw();
      }).catch(function (error) {
        if (active(serial)) note.textContent = '打开采集版本失败：' + error.message + '，可重试或选择其他版本';
      }).finally(function () {
        if (active(serial)) { busy = false; search.disabled = false; refresh.disabled = false; filter(); }
      });
    });
    search.addEventListener('input', filter);
    select.addEventListener('change', function () {
      select.title = select.selectedOptions.length ? select.selectedOptions[0].textContent : '';
    });
    refresh.addEventListener('click', load);
    latest.addEventListener('click', function () { ++request; stopReads(); options.onLatest(); });
    load();
  };
})();
