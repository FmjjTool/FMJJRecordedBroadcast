(function () {
  'use strict';
  var labels = { title: '标题', artist: '艺术家', album: '专辑', albumartist: '专辑艺术家',
    year: '发行日期', track: '音轨', track_count: '总音轨', disc: '碟号', disc_count: '总碟数',
    genre: '风格', composer: '作曲家', lyricist: '作词家', comment: '注释', lyrics: '歌词', cover: '封面' };
  var sources = { netease: '网易云音乐', qq: 'QQ音乐', kugou: '酷狗音乐', kuwo: '酷我音乐' };
  var textKeys = ['title', 'artist', 'album', 'albumartist', 'year', 'track', 'track_count',
    'disc', 'disc_count', 'genre', 'composer', 'lyricist', 'comment', 'lyrics'];
  var manualKeys = ['title', 'artist', 'album', 'year', 'track', 'disc', 'genre', 'comment'];
  var settingsWrite = null;
  window.addEventListener('beforeunload', function (event) {
    if (!settingsWrite) return;
    event.preventDefault();
    event.returnValue = '';
  });
  window.musicTagSettingsState = function () { return settingsWrite ? settingsWrite.status : ''; };
  function setSettingsWrite(value) {
    settingsWrite = value;
    document.dispatchEvent(new CustomEvent('music-tag-settings-state'));
  }
  function canonical(value) {
    if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
    if (value && typeof value === 'object') return '{' + Object.keys(value).sort().map(function (key) {
      return JSON.stringify(key) + ':' + canonical(value[key]);
    }).join(',') + '}';
    return JSON.stringify(value);
  }

  window.createMusicTagWorkflow = function (host, o) {
    var h = o.h, serial = 0, panel = null, running = false, activeJob = '', observer = null, abortRead = null, retryTimer = null, invalidatePanel = function () {};
    var guardClose = function () { return true; };
    function setRunning(value) { running = value; if (o.onBusyChange) o.onBusyChange(); }
    var context = 'tag-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
    function current(version) { return o.isActive() && !!panel && panel.isConnected && version === serial; }
    function signature() { return o.signature(); }
    function button(text, action, primary) {
      return h('button', { class: 'btn' + (primary ? ' primary' : ''), type: 'button', onclick: action }, text);
    }
    function input(label, value, attrs) {
      var control = h('input', Object.assign({ class: 'input', type: 'text', value: value || '', 'aria-label': label }, attrs || {}));
      return { control: control, node: h('label', null, h('span', { class: 'muted small' }, label), control) };
    }
    function checkbox(label, checked) {
      var control = h('input', { type: 'checkbox', checked: !!checked });
      return { control: control, node: h('label', { class: 'check' }, control, label) };
    }
    function excerpt(value) { value = String(value == null ? '' : value); return value.length > 300 ? value.slice(0, 300) + '…' : value || '（空）'; }
    function changesText(changes) {
      return changes.map(function (change) {
        return (labels[change.field] || change.field) + '：' + excerpt(change.before) + ' → ' + excerpt(change.after);
      }).join('\n');
    }
    function cancelJob() { if (activeJob) o.post('/api/jobs/' + activeJob + '/cancel', {}).catch(function () {}); activeJob = ''; }
    function close(force) {
      if (force !== true && !guardClose()) return false;
      if (observer) observer.disconnect(); observer = null;
      if (abortRead) abortRead(); abortRead = null;
      if (retryTimer) clearTimeout(retryTimer); retryTimer = null;
      cancelJob(); serial++; setRunning(false); panel = null; invalidatePanel = function () {}; guardClose = function () { return true; }; host.replaceChildren();
      return true;
    }
    function begin(title) {
      close(true);
      panel = h('div', { class: 'card', style: 'margin-top:8px;min-width:0' });
      panel.appendChild(h('div', { class: 'toolbar' }, h('span', { class: 'row-title', style: 'flex:1' }, title),
        button('关闭', close)));
      host.replaceChildren(panel);
      observer = new MutationObserver(function () { if (!host.isConnected || !o.isActive()) close(true); });
      observer.observe(document.documentElement, { childList: true, subtree: true });
      return serial;
    }
    function run(endpoint, payload, jobHost, notice, version, snapshot, done, settled) {
      if (running || !current(version) || o.isBusy()) return;
      setRunning(true);
      var pollErrors = 0;
      notice.textContent = '进行中；可取消任务。';
      o.post(endpoint, payload).then(function (response) {
        if (!current(version)) { o.post('/api/jobs/' + response.job + '/cancel', {}).catch(function () {}); return; }
        activeJob = response.job;
        o.watchJob(jobHost, response.job, function (job) {
          if (!current(version)) return;
          if (snapshot !== signature()) { notice.textContent = '文件、选择或内容已变化，请重新预览。'; return; }
          done(job.result || {});
        }, { cancelable: true, indeterminate: true,
          onSettled: function (job) {
            if (!current(version)) return;
            activeJob = ''; setRunning(false);
            if (retryTimer) clearTimeout(retryTimer); retryTimer = null;
            if (job.status !== 'done') notice.textContent = job.status === 'cancelled' ? '已取消，可重新开始。' : '失败：' + (job.error || '结果无法读取，请重试');
            if (settled) settled();
          }, onPollError: function (_error, retry) {
            if (!current(version)) return;
            if (++pollErrors > 3) {
              cancelJob(); setRunning(false);
              notice.textContent = '任务结果尚未核实，请关闭面板后重新预览。';
              if (settled) settled();
              return;
            }
            retryTimer = setTimeout(function () { retryTimer = null; if (current(version)) retry(); }, 1000);
          }
        });
      }).catch(function (error) {
        if (!current(version)) return;
        setRunning(false); notice.textContent = '任务是否已建立尚未核实：' + error.message + '。可关闭面板后重新预览。'; if (settled) settled();
      });
    }
    function table(hostNode, rows, columns, choose, selected) {
      var order = { order: '', asc: true }, weights = [];
      function draw() {
        hostNode.replaceChildren();
        if (!rows.length) { hostNode.appendChild(h('div', { class: 'muted small' }, '没有可用结果，请调整条件后重试。')); return; }
        var header = h('tr');
        var cols = choose ? [{ key: 'row_no', label: '选择' }].concat(columns) : columns;
        if (choose) header.appendChild(h('th', null, '选择'));
        columns.forEach(function (column) {
          var cell = h('th', { tabindex: '0', role: 'button', 'aria-sort': order.order === column.key ? order.asc ? 'ascending' : 'descending' : 'none' },
            column.label + (order.order === column.key ? order.asc ? ' ↑' : ' ↓' : ''));
          function sort() { o.cycleSort(order, column.key); draw(); }
          cell.addEventListener('click', sort);
          cell.addEventListener('keydown', function (event) { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); sort(); } });
          header.appendChild(cell);
        });
        var body = h('tbody');
        o.sortRows(rows, columns, order).forEach(function (row) {
          var tr = h('tr');
          if (choose) {
            var check = h('input', { type: 'checkbox', checked: selected.has(row.id), disabled: row.disabled,
              'aria-label': '载入 ' + (row.filename || row.title || '候选') });
            check.addEventListener('change', function () { if (check.checked) selected.add(row.id); else selected.delete(row.id); choose(row); });
            tr.appendChild(h('td', null, check));
          }
          columns.forEach(function (column) {
            tr.appendChild(h('td', { class: 'ellipsis', title: String(row[column.key] == null ? '' : row[column.key]),
              style: 'overflow-wrap:anywhere;white-space:normal' }, column.render ? column.render(row) : excerpt(row[column.key])));
          });
          body.appendChild(tr);
        });
        var grid = h('table', { class: 'db-table', style: 'width:100%;table-layout:fixed' }, h('thead', null, header), body);
        var footer = h('div', { class: 'toolbar', style: 'margin-top:8px' });
        hostNode.appendChild(h('div', { class: 'table-wrap', style: 'min-width:0' }, grid)); hostNode.appendChild(footer);
        o.columnTools(grid, footer, cols, rows, weights, { allowHorizontalScroll: false });
      }
      draw();
    }
    function text() {
      var version = begin('查找替换 · 当前文件'), snapshot = null;
      var find = input('查找文本', '', { maxlength: '1000' }), replacement = input('替换为（留空即删除）', '', { maxlength: '1000' });
      var regex = checkbox('正则表达式（Python）', false), matchCase = checkbox('区分大小写', false);
      var fields = h('div', { class: 'toolbar' }), checks = {};
      textKeys.filter(function (key) { return key in o.getForm(); }).forEach(function (key) {
        var choice = checkbox(labels[key], ['title', 'artist', 'album'].indexOf(key) >= 0); checks[key] = choice.control; fields.appendChild(choice.node);
      });
      var notice = h('div', { class: 'muted small', role: 'status' }, '预览后载入当前表单；仍需点击「写入标签」。');
      var preview = h('textarea', { class: 'textarea', rows: '7', readonly: true, 'aria-label': '替换结果预览' });
      var jobs = h('div');
      function settings() { return JSON.stringify([find.control.value, replacement.control.value, regex.control.checked, matchCase.control.checked,
        Object.keys(checks).map(function (key) { return [key, checks[key].checked]; })]); }
      function invalidate() { snapshot = null; apply.disabled = true; }
      var apply = button('载入表单', function () {
        if (running || o.isBusy() || !snapshot || snapshot.signature !== signature() || snapshot.settings !== settings()) { invalidate(); notice.textContent = '内容已变化，请重新预览。'; return; }
        o.stageCurrent(snapshot.fields, null); invalidate(); notice.textContent = '已载入草稿，请核对后写入标签。';
      }, true); apply.disabled = true;
      var start = button('预览替换', function () {
        if (running) return;
        invalidate(); var form = o.getForm(), chosen = Object.keys(checks).filter(function (key) { return checks[key].checked; });
        var state = signature(), optionsState = settings();
        run('/api/tools/music-tag/text/preview', { rows: [{ id: 'current', filename: o.filename, fields: form }], fields: chosen,
          find: find.control.value, replacement: replacement.control.value, regex: regex.control.checked, match_case: matchCase.control.checked }, jobs, notice, version, state, function (data) {
            if (optionsState !== settings()) { notice.textContent = '查找条件已变化，请重新预览。'; return; }
            var row = data.rows[0]; preview.value = changesText(row.changes); snapshot = { signature: state, settings: optionsState, fields: row.fields };
            apply.disabled = !row.changes.length; notice.textContent = '命中 ' + data.total_matches + ' 处；载入后仅改当前草稿。';
          });
      });
      panel.appendChild(h('div', { class: 'form-grid' }, find.node, replacement.node));
      panel.appendChild(h('div', { class: 'toolbar' }, regex.node, matchCase.node)); panel.appendChild(fields);
      panel.appendChild(preview); panel.appendChild(notice); panel.appendChild(h('div', { class: 'toolbar' }, start, apply)); panel.appendChild(jobs);
      panel.addEventListener('input', invalidate); panel.addEventListener('change', invalidate); invalidatePanel = invalidate;
    }
    function xlsx() {
      var version = begin('XLSX 表格匹配 · 所选文件'), workbook = null, snapshot = null, mapping = [], chosen = new Set();
      var picker = h('input', { type: 'file', accept: '.xlsx', 'aria-label': '选择 XLSX 表格' });
      var notice = h('div', { class: 'muted small', role: 'status' }, '选择不含宏的 XLSX，最多 1 MiB、500 行、32 列。最多 100 个文件和 20,000 组匹配。');
      var mapHost = h('div', { class: 'form-grid' }), resultHost = h('div'), jobs = h('div');
      function mappingValue() { return mapping.map(function (select) { return select.value; }); }
      function invalidate() { snapshot = null; chosen.clear(); load.disabled = true; }
      var start = button('预览匹配', function () {
        if (running || !workbook) return;
        invalidate(); var state = signature(), map = mappingValue();
        setRunning(true); notice.textContent = '正在读取所选文件的标签草稿…';
        o.getRows(function () { return current(version) && state === signature(); }).then(function (rows) {
          if (!current(version)) return;
          setRunning(false); if (state !== signature()) { notice.textContent = '选择或内容已变化，请重新预览。'; return; }
          run('/api/tools/music-tag/xlsx/preview', { workbook: workbook.workbook, mapping: map,
            rows: rows.map(function (row) { return { id: row.id, filename: row.filename, fields: row.fields }; }) }, jobs, notice, version, state, function (data) {
              if (JSON.stringify(map) !== JSON.stringify(mappingValue())) { notice.textContent = '映射已变化，请重新预览。'; return; }
              var byId = {}; rows.forEach(function (row) { byId[row.id] = row; });
              var records = data.rows.map(function (row) { return Object.assign({}, row, { filename: byId[row.id].filename,
                status: row.matched ? '已匹配' : '未匹配', disabled: !row.matched, detail: changesText(row.changes) }); });
              snapshot = { signature: state, mapping: JSON.stringify(map), result: data.rows, rows: byId };
              data.rows.forEach(function (row) { if (row.matched) chosen.add(row.id); });
              table(resultHost, records, [{ key: 'filename', label: '文件' }, { key: 'score', label: '匹配分' },
                { key: 'status', label: '状态' }, { key: 'detail', label: '草稿变更' }], function () { load.disabled = !chosen.size; }, chosen);
              load.disabled = !chosen.size; notice.textContent = '匹配 ' + chosen.size + '/' + rows.length + ' 个文件；仅填非空单元格，请核对勾选。';
            });
        }).catch(function (error) { if (current(version)) { setRunning(false); notice.textContent = '读取失败：' + error.message; } });
      });
      var load = button('载入勾选草稿', function () {
        if (running || o.isBusy() || !snapshot || snapshot.signature !== signature() || snapshot.mapping !== JSON.stringify(mappingValue())) { invalidate(); notice.textContent = '内容或选择已变化，请重新预览。'; return; }
        var entries = snapshot.result.filter(function (row) { return chosen.has(row.id) && row.matched; }).map(function (row) {
          return { rel: snapshot.rows[row.id].rel, fields: row.patch };
        });
        if (!entries.length) return;
        try { o.stageRows(entries); }
        catch (error) { notice.textContent = '载入失败：' + error.message; return; }
        invalidate(); notice.textContent = '已载入 ' + entries.length + ' 个文件草稿；请逐个打开核对并写入标签。';
      }, true); load.disabled = true;
      picker.addEventListener('change', function () {
        if (running) return;
        invalidate(); workbook = null; mapping = []; mapHost.replaceChildren(); resultHost.replaceChildren();
        var file = picker.files && picker.files[0]; if (!file) return;
        if (!/\.xlsx$/i.test(file.name) || !file.size || file.size > 1048576) { notice.textContent = '请选择不含宏且不超过 1 MiB 的 .xlsx 文件。'; return; }
        var state = signature(), reader = new FileReader();
        setRunning(true); notice.textContent = '正在读取所选表格…';
        abortRead = function () { if (reader.readyState === FileReader.LOADING) reader.abort(); };
        reader.onerror = function () { abortRead = null; if (current(version)) { setRunning(false); notice.textContent = '读取表格失败，请重新选择。'; } };
        reader.onload = function () {
          abortRead = null; if (!current(version)) return;
          setRunning(false); if (state !== signature()) return;
          var data = String(reader.result || '').split(',')[1] || '';
          run('/api/tools/music-tag/xlsx/upload', { filename: file.name, data: data }, jobs, notice, version, state, function (result) {
            workbook = result;
            result.headers.forEach(function (label, index) {
              var select = h('select', { class: 'select', 'aria-label': '列映射 ' + (label || index + 1) }, h('option', { value: '' }, '不使用'));
              result.fields.forEach(function (field) { select.appendChild(h('option', { value: field.key }, field.label)); });
              select.value = result.mapping[index] || ''; select.addEventListener('change', invalidate); mapping.push(select);
              mapHost.appendChild(h('label', null, h('span', { class: 'muted small' }, label || '列 ' + (index + 1)), select));
            });
            notice.textContent = '表格 ' + result.row_count + ' 行；每个字段只能映射一列。会话保留 5 分钟。';
          });
        };
        reader.readAsDataURL(file);
      });
      panel.appendChild(picker); panel.appendChild(notice); panel.appendChild(mapHost);
      panel.appendChild(h('div', { class: 'toolbar' }, start, load)); panel.appendChild(resultHost); panel.appendChild(jobs); invalidatePanel = invalidate;
    }
    function manual() {
      var version = begin('手动网络匹配 · 当前文件'), form = o.getForm(), search = null, selected = '', snapshot = null;
      var title = input('标题 *', form.title || o.filename.replace(/\.[^.]*$/, ''), { maxlength: '512' });
      var artist = input('艺术家', form.artist, { maxlength: '512' }), album = input('专辑', form.album, { maxlength: '512' });
      var sourceHost = h('div', { class: 'toolbar' }), sourceChecks = {}, fieldHost = h('div', { class: 'toolbar' }), fieldChecks = {};
      Object.keys(sources).forEach(function (key) { var choice = checkbox(sources[key], true); sourceChecks[key] = choice.control; sourceHost.appendChild(choice.node); });
      manualKeys.concat(['lyrics', 'cover']).forEach(function (key) {
        var choice = checkbox(labels[key], manualKeys.indexOf(key) >= 0); fieldChecks[key] = choice.control; fieldHost.appendChild(choice.node);
      });
      var notice = h('div', { class: 'muted small', role: 'status' }, '填写标题并选择来源，先搜索再预览。歌词与封面按需勾选，载入仅修改草稿。');
      var resultHost = h('div'), jobs = h('div'), preview = h('textarea', { class: 'textarea', rows: '7', readonly: true, 'aria-label': '候选草稿预览' });
      var coverPreview = h('div');
      function querySignature() { return JSON.stringify([title.control.value, artist.control.value, album.control.value,
        Object.keys(sourceChecks).filter(function (key) { return sourceChecks[key].checked; })]); }
      function fieldsSignature() { return JSON.stringify(Object.keys(fieldChecks).map(function (key) { return [key, fieldChecks[key].checked]; })); }
      function invalidate() { snapshot = null; load.disabled = true; }
      var load = button('载入表单草稿', function () {
        if (running || o.isBusy() || !snapshot || snapshot.signature !== signature() || snapshot.fields !== fieldsSignature()
            || snapshot.query !== querySignature() || snapshot.selected !== selected) { invalidate(); notice.textContent = '内容或候选已变化，请重新预览。'; return; }
        var previous = o.getForm().year || '', next = snapshot.result.fields.year;
        if (next && next.length < previous.length && !window.confirm('当前发行日期为 ' + previous
            + '，候选只提供 ' + next + '。仍要用较短的日期替换草稿吗？')) return;
        try { o.stageCurrent(snapshot.result.fields, snapshot.result.picture, snapshot.pictureIdentity); }
        catch (error) { notice.textContent = '载入失败：' + error.message; return; }
        invalidate(); notice.textContent = '已载入表单草稿；封面只替换前封面，其他图片保留。请核对后写入标签。';
      }, true); load.disabled = true;
      var searchButton = button('搜索候选', function () {
        if (running) return;
        invalidate(); search = null; selected = ''; resultHost.replaceChildren(); preview.value = ''; coverPreview.replaceChildren();
        var query = querySignature(), state = signature();
        run('/api/tools/music-tag/manual/search', { context: context, title: title.control.value, artist: artist.control.value, album: album.control.value,
          sources: Object.keys(sourceChecks).filter(function (key) { return sourceChecks[key].checked; }) }, jobs, notice, version, state, function (result) {
          if (query !== querySignature() || result.context !== context) { notice.textContent = '查询条件已变化，请重新搜索。'; return; }
          search = { data: result, query: query };
          var rows = result.candidates.map(function (candidate) { return Object.assign({}, candidate, { detail: [candidate.artist, candidate.album].filter(Boolean).join(' · '),
            choose: '', score: candidate.scores.map(function (score) { return Math.round(score * 100) + '%'; }).join(' / ') }); });
          table(resultHost, rows, [{ key: 'title', label: '候选标题', render: function (candidate) {
            var radio = h('input', { type: 'radio', name: context, checked: selected === candidate.id, 'aria-label': '选择候选 ' + candidate.title });
            radio.addEventListener('change', function () { selected = candidate.id; invalidate(); });
            return h('label', { class: 'check' }, radio, candidate.title);
          } }, { key: 'detail', label: '艺术家 / 专辑' }, { key: 'source_name', label: '来源' }, { key: 'score', label: '相似度' }]);
          notice.textContent = '候选 ' + rows.length + ' 首；' + result.sources.map(function (item) {
            return sources[item.source] + '：' + ({ ready: '已完成', empty: '无结果', error: '失败，可重试' })[item.status];
          }).join('，');
        });
      });
      var previewButton = button('预览候选', function () {
        if (running || !search || !selected || search.query !== querySignature()) { notice.textContent = '请先搜索并选择一个候选。'; return; }
        invalidate(); var state = signature(), selectedNow = selected, fieldState = fieldsSignature(), query = querySignature(), pictureIdentity = null;
        var preparation = fieldChecks.cover.checked ? o.preparePictures() : Promise.resolve(null);
        setRunning(true); notice.textContent = '正在准备候选预览…';
        preparation.then(function (identity) {
          if (!current(version)) return;
          setRunning(false); if (state !== signature()) { notice.textContent = '文件或内容已变化，请重新预览。'; return; }
          pictureIdentity = identity;
          run('/api/tools/music-tag/manual/preview', { search: search.data.search, candidate: selectedNow, context: context,
            fields: manualKeys.filter(function (key) { return fieldChecks[key].checked; }), lyrics: fieldChecks.lyrics.checked, cover: fieldChecks.cover.checked },
          jobs, notice, version, state, function (result) {
            if (selected !== selectedNow || fieldState !== fieldsSignature() || query !== querySignature()
                || result.context !== context || result.candidate !== selectedNow) { notice.textContent = '候选或字段已变化，请重新预览。'; return; }
            var before = o.getForm(); preview.value = changesText(Object.keys(result.fields).map(function (key) {
              return { field: key, before: before[key], after: result.fields[key] };
            })); coverPreview.replaceChildren();
            if (result.picture) coverPreview.appendChild(h('img', { src: 'data:' + result.picture.mime + ';base64,' + result.picture.data,
              alt: '候选前封面预览', style: 'max-width:100%;width:160px;max-height:160px;object-fit:contain' }));
            snapshot = { signature: state, fields: fieldState, query: query, selected: selectedNow, result: result, pictureIdentity: pictureIdentity };
            load.disabled = false; notice.textContent = '已生成候选草稿，请核对文字、歌词与封面后载入。';
          });
        }).catch(function (error) { if (current(version)) { setRunning(false); notice.textContent = '预览失败：' + error.message; } });
      });
      panel.appendChild(h('div', { class: 'form-grid' }, title.node, artist.node, album.node)); panel.appendChild(sourceHost);
      panel.appendChild(h('div', { class: 'toolbar' }, searchButton)); panel.appendChild(resultHost); panel.appendChild(fieldHost);
      panel.appendChild(h('div', { class: 'toolbar' }, previewButton, load)); panel.appendChild(preview); panel.appendChild(coverPreview); panel.appendChild(notice); panel.appendChild(jobs);
      [title.control, artist.control, album.control].concat(Object.values(sourceChecks)).forEach(function (control) {
        control.addEventListener('input', function () { search = null; invalidate(); }); control.addEventListener('change', function () { search = null; invalidate(); });
      });
      Object.values(fieldChecks).forEach(function (control) { control.addEventListener('change', invalidate); }); invalidatePanel = invalidate;
    }
    function settings() {
      var version = begin('音乐标签设置'), revision = '', loaded = false, saving = false, checking = false, baseline = '', controls = {}, modes = {}, overwrite = {};
      var content = h('div'), notice = h('div', { class: 'muted small', role: 'status' }, '正在读取设置…');
      function lock(value) { content.querySelectorAll('input,select').forEach(function (control) { control.disabled = value; }); }
      function values() {
        var patch = { id3_version: Number(controls.id3_version.value), connector: controls.connector.value, threads: Number(controls.threads.value),
          use_filename_only: controls.use_filename_only.checked, use_artist: controls.use_artist.checked, use_album: controls.use_album.checked,
          sources: Object.keys(sources).filter(function (key) { return controls[key].checked; }), modes: {}, overwrite: {} };
        Object.keys(modes).forEach(function (key) { patch.modes[key] = Number(modes[key].value); patch.overwrite[key] = overwrite[key].checked; });
        return patch;
      }
      function sync() {
        if (!current(version)) return;
        save.disabled = !loaded || saving || checking || !!settingsWrite;
        read.disabled = saving || checking || !!settingsWrite && settingsWrite.status === 'saving';
        read.textContent = settingsWrite ? '核对保存结果' : '重新读取';
        lock(saving || checking || !!settingsWrite);
        if (o.onBusyChange) o.onBusyChange();
      }
      function draw(state) {
        content.replaceChildren(); controls = {}; modes = {}; overwrite = {};
        var id3 = h('select', { class: 'select', 'aria-label': 'ID3 版本' }, h('option', { value: '3' }, 'ID3v2.3'), h('option', { value: '4' }, 'ID3v2.4')); id3.value = String(state.id3_version); controls.id3_version = id3;
        var connector = input('艺术家连接符', state.connector, { maxlength: '8' }), threads = input('匹配并发', state.threads, { type: 'number', min: '1', max: '8', step: '1' });
        controls.connector = connector.control; controls.threads = threads.control;
        content.appendChild(h('div', { class: 'form-grid' }, h('label', null, h('span', { class: 'muted small' }, 'ID3 版本'), id3), connector.node, threads.node));
        var flags = h('div', { class: 'toolbar' });
        [['use_filename_only', '仅用文件名'], ['use_artist', '查询使用艺术家'], ['use_album', '查询使用专辑']].forEach(function (entry) {
          var choice = checkbox(entry[1], state[entry[0]]); controls[entry[0]] = choice.control; flags.appendChild(choice.node);
        }); content.appendChild(flags);
        var sourceHost = h('div', { class: 'toolbar' }); Object.keys(sources).forEach(function (key) {
          var choice = checkbox(sources[key], state.sources.indexOf(key) >= 0); controls[key] = choice.control; sourceHost.appendChild(choice.node);
        }); content.appendChild(sourceHost);
        Object.keys(state.modes).forEach(function (key) {
          var media = key === 'lyrics' || key === 'cover', select = h('select', { class: 'select', 'aria-label': labels[key] + '自动匹配方式' });
          (media ? ['内嵌', '同名文件', '内嵌与同名文件', '不处理'] : ['匹配', '不处理']).forEach(function (label, index) { select.appendChild(h('option', { value: index }, label)); });
          select.value = String(state.modes[key] || 0); modes[key] = select; var replace = checkbox('覆盖已有值', state.overwrite[key]); overwrite[key] = replace.control;
          content.appendChild(h('div', { class: 'toolbar' }, h('span', { style: 'min-width:5em' }, labels[key] || key), select, replace.node));
        }); loaded = true; baseline = canonical(values());
      }
      function matching(actual, desired) {
        return actual && Object.keys(desired).every(function (key) { return canonical(actual[key]) === canonical(desired[key]); });
      }
      var save = button('保存设置', function () {
        if (!loaded || saving || checking || settingsWrite || o.isBusy() || !current(version)) return;
        var patch = values();
        if (!Number.isInteger(patch.threads) || patch.threads < 1 || patch.threads > 8 || !patch.sources.length || !patch.connector || patch.connector.length > 8) {
          notice.textContent = '保存失败：请核对连接符、1–8 的并发数及至少一个来源。'; return;
        }
        var pending = { status: 'saving', draft: patch, revision: revision };
        saving = true; setSettingsWrite(pending); setRunning(true); sync(); notice.textContent = '正在保存设置；请等待结果后再切换文件或执行其它操作。';
        o.post('/api/music-tag/settings', { settings: patch, revision: revision }).then(function (result) {
          if (!result || result.saved !== true || typeof result.revision !== 'string' || !matching(result.settings, patch)) throw new Error('保存结果需要核对');
          if (settingsWrite === pending) setSettingsWrite(null);
          if (!current(version)) return;
          revision = result.revision; baseline = canonical(values()); notice.textContent = '设置已保存，后续匹配与标签写入共用。';
        }).catch(function () {
          if (settingsWrite === pending) { pending.status = 'unknown'; setSettingsWrite(pending); }
          if (current(version)) notice.textContent = '保存结果尚未核实，草稿已保留；请点击「核对保存结果」读取当前设置。不会自动重复保存。';
        }).then(function () {
          saving = false; setRunning(false); sync();
        });
      }, true); save.disabled = true;
      function load(reconcile) {
        if (saving || checking || settingsWrite && settingsWrite.status === 'saving') return;
        var unresolved = settingsWrite;
        if (unresolved && !reconcile && loaded) return;
        checking = true; sync();
        o.api('/api/music-tag/settings').then(function (result) {
          if (!current(version)) return;
          if (!result || typeof result.revision !== 'string' || !result.settings) throw new Error('当前设置无法核对');
          revision = result.revision;
          if (unresolved) {
            if (!loaded) draw(unresolved.draft);
            if (reconcile && settingsWrite === unresolved) {
              setSettingsWrite(null);
              if (matching(result.settings, unresolved.draft)) {
                baseline = canonical(values()); notice.textContent = '已核实当前设置与本次草稿一致，设置已保存。';
              } else {
                var draft = values(); draw(result.settings); var ownerBaseline = baseline; draw(draft); baseline = ownerBaseline;
                notice.textContent = '已核实当前保存值与本次草稿不同；草稿已保留。可重新读取查看当前值，或核对草稿后再次保存。';
              }
            } else notice.textContent = '上次保存结果尚未核实，草稿已保留；请点击「核对保存结果」。';
          } else {
            draw(result.settings); notice.textContent = '设置与桌面共用；自动匹配方式及覆盖选项仅影响后续自动匹配。';
          }
        }).catch(function () {
          if (current(version)) notice.textContent = '当前设置尚未核实，草稿已保留；可重新读取。';
        }).then(function () { checking = false; sync(); });
      }
      var read = button('重新读取', function () {
        if (saving || checking) return;
        if (settingsWrite) { load(true); return; }
        if (!loaded || baseline === canonical(values()) || window.confirm('重新读取会放弃本面板尚未保存的设置。继续？')) load(false);
      });
      guardClose = function () {
        if (settingsWrite) {
          notice.textContent = settingsWrite.status === 'saving' ? '设置仍在保存，请等待结果后关闭。' : '保存结果尚未核实，请先点击「核对保存结果」。';
          return false;
        }
        return !loaded || baseline === canonical(values()) || window.confirm('关闭将放弃尚未保存的音乐标签设置。继续？');
      };
      panel.appendChild(content); panel.appendChild(notice); panel.appendChild(h('div', { class: 'toolbar' }, read, save)); load(false);
    }
    return { open: function (kind) { if (running || o.isBusy() || settingsWrite && kind !== 'settings') return; if (settingsWrite && panel && panel.isConnected) return; if (!guardClose()) return; ({ text: text, xlsx: xlsx, manual: manual, settings: settings })[kind](); },
      invalidate: function () { invalidatePanel(); }, close: close, isRunning: function () { return running || !!settingsWrite; } };
  };
})();
