(function () {
  'use strict';

  window.createVideoCommentsCard = function (options) {
    var h = options.h;
    var post = options.post;
    var toast = options.toast;
    var watchJob = options.watchJob;
    var reload = options.reload;
    var authorMode = false;
    var running = false;
    var platformSel = h('select', { class: 'select', 'aria-label': '平台' },
      h('option', { value: 'douyin' }, '抖音'),
      h('option', { value: 'bili' }, 'B站'),
      h('option', { value: 'weibo' }, '微博'));
    var modeBtn = h('button', {
      class: 'btn', type: 'button', id: 'comments-mode',
      style: 'min-width:76px', 'aria-pressed': 'false'
    }, '视频');
    var urlInput = h('input', {
      class: 'input grow', id: 'comments-url', 'aria-label': '视频链接或 ID'
    });
    var countInput = h('input', {
      class: 'input', id: 'comments-count', style: 'width:76px',
      type: 'number', min: '1', max: '10', value: '3',
      'aria-label': '视频数'
    });
    var pagesInput = h('input', {
      class: 'input', id: 'comments-pages', style: 'width:76px',
      type: 'number', min: '1', max: '50', value: '5',
      'aria-label': '页数'
    });
    var authorRow = h('div', {
      class: 'toolbar hidden', id: 'comments-author-options',
      style: 'margin-top:8px'
    },
      h('span', { class: 'small' }, '视频数'), countInput,
      h('span', { class: 'small' }, '页数'), pagesInput);
    var pngCb = h('input', { type: 'checkbox', checked: true });
    var rawCb = h('input', { type: 'checkbox', checked: true });
    var kwInput = h('input', {
      class: 'input', placeholder: '关键词', 'aria-label': '关键词',
      style: 'width:130px'
    });
    var userInput = h('input', {
      class: 'input', placeholder: '昵称', 'aria-label': '昵称',
      style: 'width:120px'
    });
    var likesInput = h('input', {
      class: 'input', placeholder: '最少点赞', 'aria-label': '最少点赞',
      style: 'width:90px', type: 'number', min: '0'
    });
    var imageSel = h('select', { class: 'select', 'aria-label': '评论类型' },
      h('option', { value: 'all' }, '全部评论'),
      h('option', { value: 'has' }, '仅带图'),
      h('option', { value: 'text' }, '仅纯文字'));
    var sortSel = h('select', { class: 'select', 'aria-label': '排序' },
      h('option', { value: 'default' }, '默认排序'),
      h('option', { value: 'likes' }, '按点赞'),
      h('option', { value: 'time' }, '按时间'));
    var btn = h('button', {
      class: 'btn primary', type: 'button', id: 'comments-fetch'
    }, '抓取评论');
    var jobHost = h('div');

    function syncMode() {
      if (platformSel.value !== 'douyin') authorMode = false;
      modeBtn.textContent = authorMode ? '作者' : '视频';
      modeBtn.disabled = running || platformSel.value !== 'douyin';
      modeBtn.setAttribute('aria-pressed', String(authorMode));
      modeBtn.setAttribute('aria-label', platformSel.value !== 'douyin'
        ? '当前平台仅支持视频模式'
        : (authorMode ? '当前为作者模式，点击切换为视频模式'
          : '当前为视频模式，点击切换为作者模式'));
      modeBtn.title = platformSel.value === 'douyin'
        ? (authorMode ? '点击切换为视频模式' : '点击切换为作者模式')
        : '当前平台仅支持视频模式';
      modeBtn.style.borderColor = authorMode ? 'var(--accent)' : '';
      modeBtn.style.background = authorMode ? 'var(--panel-3)' : '';
      modeBtn.style.color = authorMode ? 'var(--link)' : '';
      authorRow.classList.toggle('hidden', !authorMode);
      urlInput.placeholder = authorMode
        ? '抖音作者主页链接或 sec_uid'
        : ({ douyin: '抖音视频链接或 aweme_id',
          bili: 'B站视频链接、BV / AV 号或动态链接',
          weibo: '微博链接或 ID' }[platformSel.value]);
      urlInput.setAttribute('aria-label', authorMode
        ? '作者主页链接或 sec_uid' : '视频链接或 ID');
    }

    function setRunning(value) {
      running = value;
      btn.disabled = value;
      btn.textContent = value ? '抓取中…' : '抓取评论';
      platformSel.disabled = value;
      urlInput.disabled = value;
      countInput.disabled = value;
      pagesInput.disabled = value;
      syncMode();
    }

    modeBtn.addEventListener('click', function () {
      if (running || platformSel.value !== 'douyin') return;
      authorMode = !authorMode;
      syncMode();
    });
    platformSel.addEventListener('change', syncMode);
    btn.addEventListener('click', function () {
      if (running) return;
      if (!urlInput.value.trim()) {
        toast(authorMode ? '请输入作者主页链接或 sec_uid'
          : '请输入视频链接或 ID', 'warning');
        urlInput.focus();
        return;
      }
      if (!pngCb.checked && !rawCb.checked) {
        toast('请至少选择一种导出内容', 'warning');
        return;
      }
      if (authorMode && (!countInput.checkValidity()
          || !pagesInput.checkValidity())) {
        toast('视频数需为 1–10，页数需为 1–50', 'warning');
        (!countInput.checkValidity() ? countInput : pagesInput).focus();
        return;
      }
      var payload = {
        platform: platformSel.value,
        mode: authorMode ? 'author' : 'video',
        url: urlInput.value.trim(),
        count: authorMode ? Number(countInput.value) || 3 : 1,
        pages: authorMode ? Number(pagesInput.value) || 5 : 5,
        png: pngCb.checked,
        raw: rawCb.checked,
        keyword: kwInput.value.trim(),
        user: userInput.value.trim(),
        min_likes: Number(likesInput.value) || 0,
        image_mode: imageSel.value,
        sort_by: sortSel.value
      };
      setRunning(true);
      post('/api/tools/artifacts/comments', payload).then(function (result) {
        watchJob(jobHost, result.job, function (job) {
          setRunning(false);
          var outcome = job.result || {};
          toast(outcome.summary || '抓取已完成', 'success');
          reload();
        }, {
          cancelable: true,
          onSettled: function (job) {
            setRunning(false);
            if (job.status === 'error') {
              toast('抓取失败：' + (job.error || '未取得结果，请重试'), 'error');
            }
          }
        });
      }).catch(function (error) {
        setRunning(false);
        toast('抓取失败：' + error.message, 'error');
      });
    });
    syncMode();

    return h('div', { class: 'card', style: 'margin-bottom:12px' },
      h('div', { class: 'row-title' }, '抓取'),
      h('div', { class: 'toolbar', style: 'margin-top:8px' },
        h('span', { class: 'small' }, '平台'), platformSel, modeBtn, urlInput,
        h('label', { class: 'small' }, pngCb, ' 导出长图'),
        h('label', { class: 'small' }, rawCb, ' 保存原始数据'), btn),
      authorRow,
      h('div', { class: 'toolbar', style: 'margin-top:8px' },
        kwInput, userInput, likesInput, imageSel, sortSel),
      h('div', { class: 'muted small', style: 'margin-top:6px' },
        '导出到「评论区/<平台>/<视频ID>/」，可在下方产物列表预览长图或下载；'
        + '作者模式支持抖音主页，按视频数依次抓取并导出。'),
      jobHost);
  };
  var closeSavedComments = null;

  window.openSavedCommentsResults = function (options, rel) {
    if (closeSavedComments) closeSavedComments();
    var h = options.h, post = options.post, toast = options.toast;
    var previousFocus = document.activeElement;
    var dataset = '', rows = [], selected = Object.create(null);
    var sequence = 0, operation = 0, page = 1, pages = 1;
    var closed = false, loading = true, dirty = true, preparing = false;
    var submitting = false, unknown = false, intent = null, ownerSequence = 0;
    var knownJob = '', jobSequence = 0;
    var prefix = '/api/tools/artifacts/comments/saved/';
    var status = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite' }, '正在读取已保存评论…');
    var selectedText = h('span', { class: 'small' });
    var sourceText = h('div', { class: 'muted small', style: 'word-break:break-all' });
    var keyword = h('input', { class: 'input', 'aria-label': '已保存评论关键词', maxlength: '128', style: 'width:150px' });
    var user = h('input', { class: 'input', 'aria-label': '已保存评论昵称', maxlength: '128', style: 'width:130px' });
    var likes = h('input', { class: 'input', type: 'number', min: '0', max: '1000000000000', step: '1', value: '0', 'aria-label': '已保存评论最少点赞', style: 'width:100px' });
    var images = h('select', { class: 'select', 'aria-label': '已保存评论类型' },
      h('option', { value: 'all' }, '全部评论'), h('option', { value: 'has' }, '仅带图'), h('option', { value: 'text' }, '仅纯文字'));
    var sort = h('select', { class: 'select', 'aria-label': '已保存评论排序' },
      h('option', { value: 'default' }, '源文件顺序'), h('option', { value: 'likes' }, '按点赞'), h('option', { value: 'time' }, '按时间'));
    var apply = h('button', { class: 'btn', type: 'submit' }, '筛选');
    var body = h('tbody');
    var table = h('div', { class: 'table-wrap', style: 'max-height:45vh;overflow:auto' },
      h('table', { style: 'width:100%;table-layout:fixed' },
        h('thead', null, h('tr', null,
          h('th', { style: 'width:42px' }, '选择'), h('th', { style: 'width:110px' }, '昵称'),
          h('th', null, '评论'), h('th', { style: 'width:62px' }, '点赞'), h('th', { style: 'width:48px' }, '图片'))), body));
    var selectPage = h('button', { class: 'btn mini', type: 'button' }, '选择本页');
    var clear = h('button', { class: 'btn mini', type: 'button' }, '清空选择');
    var first = h('button', { class: 'btn mini', type: 'button' }, '首页');
    var prev = h('button', { class: 'btn mini', type: 'button' }, '上一页');
    var next = h('button', { class: 'btn mini', type: 'button' }, '下一页');
    var last = h('button', { class: 'btn mini', type: 'button' }, '末页');
    var pageText = h('span', { class: 'small', style: 'white-space:nowrap' });
    var jumpInput = h('input', { class: 'input', type: 'number', min: '1', max: '1', step: '1',
      value: '1', inputmode: 'numeric', 'aria-label': '已保存评论页码', style: 'width:72px;min-width:0' });
    var jump = h('button', { class: 'btn mini', type: 'button' }, '跳转');
    var json = h('input', { type: 'checkbox', checked: true, 'aria-label': '导出原始字段 JSON' });
    var txt = h('input', { type: 'checkbox', checked: true, 'aria-label': '导出纯文本 TXT' });
    var png = h('input', { type: 'checkbox', checked: false, 'aria-label': '导出评论长图 PNG' });
    var prepare = h('button', { class: 'btn primary', type: 'button' }, '准备导出选中评论');
    var confirmText = h('span', { class: 'small' });
    var confirm = h('button', { class: 'btn primary', type: 'button' }, '确认生成新文件');
    var confirmation = h('div', { class: 'toolbar hidden' }, confirmText, confirm);
    var checkedUnknown = h('button', { class: 'btn mini hidden', type: 'button' }, '已检查任务，重新准备');
    var observeJob = h('button', { class: 'btn mini hidden', type: 'button' }, '重新读取导出任务');
    var jobHost = h('div');
    var close = h('button', { class: 'btn mini', type: 'button' }, '关闭');
    var form = h('form', { class: 'toolbar', style: 'margin:10px 0' },
      h('label', { class: 'small' }, '关键词 ', keyword),
      h('label', { class: 'small' }, '昵称 ', user),
      h('label', { class: 'small' }, '最少点赞 ', likes), images, sort, apply);
    var overlay = h('div', { class: 'preview-overlay comments-saved-overlay' },
      h('div', { class: 'preview-box', role: 'dialog', 'aria-modal': 'true',
        'aria-label': '再次筛选已保存评论', style: 'width:min(1050px,96vw);max-height:94vh;overflow:auto;padding:14px;display:block' },
      h('div', { class: 'preview-caption' }, h('strong', { style: 'flex:1' }, '再次筛选已保存评论'), close),
      sourceText,
      h('div', { class: 'muted small', style: 'margin-top:6px' },
        '仅复用此文件已经保存的评论，无法恢复首次保存时过滤掉的评论。单文件上限 2 MiB / 2000 条，有效期 10 分钟。'
        + '选中项跨页保留，按源文件顺序生成新 JSON/TXT/PNG。JSON 过滤敏感信息，TXT 不下载图片；PNG 仅呈现已保存子集，最多 1000 条 / 16 页，头像和配图经受控下载，失效图片使用占位。'),
      form, status, table,
      h('div', { class: 'toolbar', style: 'margin:10px 0' }, selectPage, clear, selectedText),
      h('div', { class: 'toolbar', role: 'navigation', 'aria-label': '已保存评论分页', style: 'margin:10px 0;gap:6px' },
        first, prev, pageText, next, last,
        h('label', { class: 'small', style: 'display:flex;align-items:center;gap:6px' }, '页码', jumpInput), jump),
      h('div', { class: 'toolbar' }, h('label', { class: 'small' }, json, ' 原始字段 JSON'),
        h('label', { class: 'small' }, txt, ' 纯文本 TXT'),
        h('label', { class: 'small' }, png, ' 评论长图 PNG'), prepare),
      confirmation, checkedUnknown, observeJob, jobHost));

    function count() { return Object.keys(selected).length; }
    function formats() { return (json.checked ? ['json'] : []).concat(txt.checked ? ['txt'] : [], png.checked ? ['png'] : []); }
    function resetIntent() { operation += 1; intent = null; confirmation.classList.add('hidden'); }
    function sync() {
      var blocked = !dataset || loading || dirty || submitting;
      selectedText.textContent = '已选 ' + count() + ' 条（含其它页及当前筛选外的选中项）';
      if (png.checked && count() > 1000) selectedText.textContent += '；长图最多 1000 条，请减少选择或取消长图。';
      pageText.textContent = '第 ' + page + ' / ' + pages + ' 页';
      first.disabled = prev.disabled = blocked || page <= 1;
      last.disabled = next.disabled = blocked || page >= pages;
      jumpInput.disabled = jump.disabled = blocked;
      jumpInput.max = String(pages);
      selectPage.disabled = blocked || !rows.length;
      clear.disabled = submitting || !count();
      apply.disabled = !dataset || submitting;
      prepare.disabled = blocked || preparing || unknown || !count() || !formats().length || (png.checked && count() > 1000);
      confirm.disabled = blocked || !intent;
      json.disabled = txt.disabled = png.disabled = submitting;
      checkedUnknown.classList.toggle('hidden', !unknown);
      checkedUnknown.disabled = submitting;
      observeJob.classList.toggle('hidden', !unknown || !knownJob);
      observeJob.disabled = submitting;
      body.querySelectorAll('input').forEach(function (input) { input.disabled = blocked; });
      var all = rows.length && rows.every(function (row) { return selected[row.row_id]; });
      selectPage.textContent = all ? '取消本页' : '选择本页';
    }
    function changeSelection() { preparing = false; resetIntent(); sync(); }
    function render() {
      jumpInput.value = String(page);
      jumpInput.removeAttribute('aria-invalid');
      body.replaceChildren();
      rows.forEach(function (row) {
        var input = h('input', { type: 'checkbox', checked: !!selected[row.row_id],
          'aria-label': '选择第 ' + row.position + ' 条评论' });
        input.addEventListener('change', function () {
          if (input.checked) selected[row.row_id] = true;
          else delete selected[row.row_id];
          changeSelection();
        });
        body.appendChild(h('tr', null, h('td', null, input),
          h('td', { style: 'word-break:break-word;white-space:pre-wrap' }, row.user),
          h('td', { style: 'word-break:break-word;white-space:pre-wrap' }, row.text),
          h('td', null, String(row.likes)), h('td', null, String(row.image_count))));
      });
      if (!rows.length) body.appendChild(h('tr', null, h('td', { colspan: '5' }, '没有符合当前筛选的已保存评论')));
      sync();
    }
    function invalidate() {
      sequence += 1; loading = false; dirty = true; preparing = false;
      resetIntent(); status.textContent = '筛选条件已变化，请点击筛选。'; sync();
    }
    [keyword, user, likes, images, sort].forEach(function (control) { control.addEventListener('input', invalidate); });
    [json, txt, png].forEach(function (control) { control.addEventListener('change', changeSelection); });
    function load(target) {
      if (!dataset || closed || submitting) return;
      if (!likes.checkValidity() || likes.value === '' || !Number.isSafeInteger(Number(likes.value))) {
        status.textContent = '最少点赞需为 0–1000000000000 的整数。'; likes.focus(); return;
      }
      var serial = ++sequence, current = dataset;
      resetIntent(); loading = true; dirty = true; preparing = false;
      status.textContent = '正在筛选已保存评论…'; sync();
      post(prefix + 'query', { dataset: current, keyword: keyword.value.trim(), user: user.value.trim(),
        min_likes: Number(likes.value), image_mode: images.value, sort_by: sort.value,
        page: target, page_size: 50 }).then(function (result) {
        if (closed || serial !== sequence || dataset !== current) return;
        if (result.dataset !== current || !Array.isArray(result.rows)) throw Error('评论数据不匹配，请重新打开');
        rows = result.rows; page = result.page; pages = result.pages;
        loading = false; dirty = false;
        status.textContent = '源文件已保存 ' + result.saved_total + ' 条，当前筛选 ' + result.total + ' 条。'; render();
      }).catch(function (error) {
        if (closed || serial !== sequence) return;
        loading = false; dirty = true; status.textContent = error.message || '读取失败，请重新打开产物'; sync();
      });
    }
    form.addEventListener('submit', function (event) { event.preventDefault(); load(1); });
    first.addEventListener('click', function () { if (!first.disabled) load(1); });
    prev.addEventListener('click', function () { if (!prev.disabled) load(page - 1); });
    next.addEventListener('click', function () { if (!next.disabled) load(page + 1); });
    last.addEventListener('click', function () { if (!last.disabled) load(pages); });
    function jumpToPage() {
      if (jump.disabled) return;
      var value = jumpInput.value, target = Number(value);
      if (!/^[0-9]+$/.test(value) || !Number.isSafeInteger(target) || target < 1 || target > pages) {
        jumpInput.setAttribute('aria-invalid', 'true');
        status.textContent = '页码需为 1–' + pages + ' 的整数。';
        jumpInput.focus();
        return;
      }
      jumpInput.removeAttribute('aria-invalid');
      load(target);
    }
    jump.addEventListener('click', jumpToPage);
    jumpInput.addEventListener('keydown', function (event) {
      if (event.key !== 'Enter') return;
      event.preventDefault(); event.stopPropagation(); jumpToPage();
    });
    jumpInput.addEventListener('wheel', function () { jumpInput.blur(); }, { passive: true });
    selectPage.addEventListener('click', function () {
      if (selectPage.disabled) return;
      var all = rows.every(function (row) { return selected[row.row_id]; });
      rows.forEach(function (row) { if (all) delete selected[row.row_id]; else selected[row.row_id] = true; });
      changeSelection(); render();
    });
    clear.addEventListener('click', function () { selected = Object.create(null); changeSelection(); render(); });
    function watchExport(jobId) {
      knownJob = jobId; var serial = ++jobSequence;
      options.watchJob(jobHost, jobId, function () {}, { cancelable: true, onSettled: function (job) {
        if (closed || serial !== jobSequence || knownJob !== jobId) return;
        reconcileOwner(job);
      }, onPollError: function () {
        if (closed || serial !== jobSequence || knownJob !== jobId) return;
        submitting = false; unknown = true; resetIntent();
        status.textContent = '导出任务状态读取失败，请重新读取同一任务或核对服务端最终状态；不会自动重试导出。'; sync();
      } });
    }
    function reconcileOwner(job) {
      if (closed || !dataset) return;
      var serial = ++ownerSequence, current = dataset;
      submitting = true; unknown = true; resetIntent();
      status.textContent = '正在核对导出任务的最终状态…'; sync();
      // Read only: a public task callback alone cannot release the owner's
      // snapshot lease or authorize a second export.
      post(prefix + 'query', { dataset: current, keyword: '', user: '', min_likes: 0,
        image_mode: 'all', sort_by: 'default', page: 1, page_size: 1 }).then(function (result) {
        if (closed || serial !== ownerSequence || current !== dataset) return;
        submitting = false;
        if (result.dataset !== current || !result.export_owner || result.export_owner.state !== 'idle') {
          unknown = true; status.textContent = '导出任务仍在运行或状态待核查，请检查任务后再次核对；不会自动重试。'; sync(); return;
        }
        unknown = false;
        status.textContent = job && job.status === 'done' ? ((job.result || {}).summary || '新文件已生成，可从任务下载')
          : job ? '导出未完成，请检查任务；不会自动重试。' : '导出任务已结束，请重新核对选中范围并准备导出。';
        sync();
        if (job && job.status === 'done') toast(status.textContent, 'success');
      }).catch(function () {
        if (closed || serial !== ownerSequence || current !== dataset) return;
        submitting = false; unknown = true;
        status.textContent = '导出状态核对失败，请检查任务后再次核对；不会自动重试。'; sync();
      });
    }
    prepare.addEventListener('click', function () {
      if (prepare.disabled) return;
      resetIntent(); var serial = operation, current = dataset, expected = count();
      preparing = true; status.textContent = '正在核对选中评论与源文件…'; sync();
      post(prefix + 'prepare', { dataset: current, row_ids: Object.keys(selected), formats: formats() }).then(function (result) {
        if (closed || serial !== operation || current !== dataset) return;
        preparing = false;
        if (!result.intent || result.count !== expected) throw Error('导出范围不匹配，请重新准备');
        intent = result.intent;
        confirmText.textContent = '确认将选中的 ' + result.count + ' 条评论导出为新 ' + result.formats.join('/').toUpperCase() + ' 文件？（60 秒内有效）';
        confirmation.classList.remove('hidden'); status.textContent = result.note || '请核对导出范围后确认。'; sync();
      }).catch(function (error) {
        if (closed || serial !== operation) return;
        preparing = false; dirty = true; resetIntent(); status.textContent = error.message || '核对失败，请重新打开产物'; sync();
      });
    });
    confirm.addEventListener('click', function () {
      if (confirm.disabled || submitting || !intent) return;
      var currentIntent = intent; resetIntent(); knownJob = ''; jobSequence += 1;
      submitting = true; status.textContent = '正在提交导出任务…'; sync();
      post(prefix + 'export', { intent: currentIntent }).then(function (result) {
        if (closed) return;
        if (typeof result.job !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(result.job)) throw Error('未取得任务标识');
        status.textContent = '导出任务已创建，可在任务中下载新文件。';
        watchExport(result.job);
      }).catch(function () {
        if (closed) return;
        submitting = false; unknown = true;
        status.textContent = '提交状态不明，请先到任务页检查并核对服务端最终状态；不会自动重试。'; sync();
      });
    });
    checkedUnknown.addEventListener('click', function () {
      if (!submitting) reconcileOwner(null);
    });
    observeJob.addEventListener('click', function () {
      if (closed || submitting || !knownJob) return;
      submitting = true; unknown = true; status.textContent = '正在重新读取同一导出任务…'; sync();
      watchExport(knownJob);
    });
    function release(key) { post(prefix + 'release', { dataset: key }).catch(function () {}); }
    function finish() {
      if (closed) return;
      closed = true; sequence += 1; ownerSequence += 1; jobSequence += 1; resetIntent();
      document.removeEventListener('keydown', keydown); overlay.remove();
      if (dataset) release(dataset);
      if (closeSavedComments === finish) closeSavedComments = null;
      if (previousFocus && previousFocus.isConnected) previousFocus.focus();
    }
    function keydown(event) {
      if (event.key === 'Escape') { event.preventDefault(); finish(); }
      if (event.key === 'Tab') {
        var targets = Array.prototype.filter.call(overlay.querySelectorAll('button,input,select'), function (item) { return !item.disabled && item.getClientRects().length; });
        var first = targets[0], last = targets[targets.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
      }
    }
    close.addEventListener('click', finish);
    overlay.addEventListener('click', function (event) { if (event.target === overlay) finish(); });
    document.addEventListener('keydown', keydown);
    closeSavedComments = finish; document.body.appendChild(overlay); close.focus(); sync();
    post(prefix + 'open', { rel: rel }).then(function (result) {
      if (closed) { if (result.dataset) release(result.dataset); return; }
      if (!result.dataset || result.scope !== 'saved_subset') throw Error('评论来源不匹配，请重新打开');
      dataset = result.dataset; sourceText.textContent = result.source; load(1);
    }).catch(function (error) {
      if (closed) return;
      loading = false; dirty = true; status.textContent = error.message || '无法读取，请重新打开产物'; sync();
    });
    return overlay;
  };
}());
