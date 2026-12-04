(function () {
  'use strict';
  // Keep the single prepare/release lifecycle through page redraws and navigation.
  // This observes existing jobs; it does not replay a job whose POST is uncertain.
  function createMediaPlayback(ctx) {
    var status = { phase: 'idle', job: '', playbackId: '', ref: '', message: '', wanted: false, polls: 0 };
    var listener = null, owner = null, ready = null, stopMedia = null, reading = false, releasePromise = null, waiters = [];
    var mimeTypes = ['video/mp4', 'video/webm', 'video/quicktime', 'video/x-matroska', 'video/x-msvideo', 'video/x-flv', 'video/mp2t'];
    function keys(value, expected) { return value && typeof value === 'object' && !Array.isArray(value) && Object.keys(value).sort().join(',') === expected.slice().sort().join(','); }
    function notify() { if (listener) listener(); }
    function finish(ok) { var pending = waiters; waiters = []; pending.forEach(function (resolve) { resolve(ok); }); }
    function uncertain(message) { status.phase = 'unknown'; status.message = message; finish(false); notify(); }
    function detach() {
      if (!stopMedia) return true;
      try { if (stopMedia() !== true) throw new Error('停止状态未核实'); stopMedia = null; return true; }
      catch (_error) { uncertain('视频停止状态未核实；请重试停止，文件操作保持锁定。'); return false; }
    }
    function clear() {
      status.phase = 'idle'; status.job = ''; status.playbackId = ''; status.ref = ''; status.wanted = false; status.polls = 0;
      ready = null; status.message = '视频已停止并释放。'; finish(true); notify();
    }
    function release() {
      if (!detach()) return Promise.resolve(false);
      if (releasePromise) return releasePromise;
      if (!status.playbackId) return Promise.resolve(false);
      var id = status.playbackId;
      status.phase = 'releasing'; status.message = '正在停止视频并核对文件释放…'; notify();
      releasePromise = ctx.post('/api/image-sorter/playback/release', { playback_id: id }).then(function (data) {
        if (status.playbackId !== id) return false;
        if (!keys(data, ['released', 'state']) || typeof data.released !== 'boolean' ||
            (data.released ? data.state !== 'released' : data.state !== 'closing')) throw new Error('释放结果未核实');
        if (!data.released) { uncertain('视频仍在结束读取；请重试核对释放，文件操作未开始。'); return false; }
        clear(); return true;
      }).catch(function () {
        if (status.playbackId === id) uncertain('视频释放结果未核实；请重试核对释放，文件操作未开始。');
        return false;
      }).finally(function () { releasePromise = null; });
      return releasePromise;
    }
    function metadata(data) {
      return keys(data, ['playback_id', 'size', 'content_type']) && typeof data.playback_id === 'string' && /^[a-f0-9]{64}$/.test(data.playback_id) &&
        Number.isSafeInteger(data.size) && data.size > 0 && data.size <= 8589934592 && mimeTypes.indexOf(data.content_type) >= 0;
    }
    function poll() {
      if (reading || !status.job || status.playbackId) return;
      if (status.polls >= 180) return uncertain('播放准备仍未核实；请重试读取原任务，文件操作保持锁定。');
      var jobId = status.job; reading = true; status.polls++;
      ctx.api('/api/jobs/' + jobId).then(function (job) {
        if (status.job !== jobId || status.playbackId) return;
        if (!job || job.id !== jobId || job.kind !== 'image_sorter_playback_prepare' || ['queued', 'running', 'stopping', 'done', 'error', 'cancelled'].indexOf(job.status) < 0) throw new Error('原任务未核实');
        if (job.status === 'stopping') { status.wanted = false; ready = null; }
        if (job.status === 'done' || ((job.status === 'error' || job.status === 'cancelled') && metadata(job.result))) {
          if (!metadata(job.result)) throw new Error('播放结果未核实');
          if (job.status !== 'done') { status.wanted = false; ready = null; }
          status.playbackId = job.result.playback_id; status.phase = 'ready';
          if (status.wanted && ready) {
            try { if (ready(job.result) !== true) throw new Error('播放器已关闭'); status.message = '播放器已就绪；请使用视频控件播放。'; notify(); }
            catch (_error) { status.wanted = false; ready = null; release(); }
          } else release();
          return;
        }
        if (job.status === 'error' || job.status === 'cancelled') {
          uncertain('播放准备已结束，但文件释放状态无法核实；请在任务页核对原任务，文件操作保持锁定。'); return;
        }
        status.phase = 'preparing'; status.message = job.status === 'stopping' ? '播放准备正在停止，正在核对文件释放。' : status.wanted ? '正在准备视频播放；关闭后会核对原任务并释放。' : '播放器已关闭，正在等待原准备任务结束并释放文件。'; notify();
        setTimeout(poll, 700);
      }).catch(function () {
        if (status.job === jobId && !status.playbackId) uncertain('播放任务状态读取失败；请重试读取原任务，文件操作保持锁定。');
      }).finally(function () { reading = false; });
    }
    function stop(binding) {
      if (binding && owner !== binding) return Promise.resolve(false);
      status.wanted = false; ready = null;
      if (!detach()) return Promise.resolve(false);
      if (status.phase === 'idle') return Promise.resolve(true);
      if (status.playbackId) return release();
      if (status.phase === 'unknown') return Promise.resolve(false);
      status.message = '播放器已关闭，正在等待原准备任务结束并释放文件。'; notify();
      return new Promise(function (resolve) { waiters.push(resolve); });
    }
    return {
      status: status,
      bind: function (change) { listener = change; owner = {}; return owner; },
      busy: function () { return status.phase !== 'idle' && status.phase !== 'ready'; },
      hasWork: function () { return status.phase !== 'idle' || !!stopMedia; },
      start: function (ref, onReady) {
        if (status.phase !== 'idle' || typeof ref !== 'string' || !/^[a-f0-9]{32}:[0-9]{1,5}$/.test(ref) || typeof onReady !== 'function') return false;
        status.ref = ref; status.wanted = true; status.phase = 'submitting'; status.message = '正在提交视频准备任务…'; ready = onReady; notify();
        ctx.post('/api/image-sorter/playback/prepare', { ref: ref }).then(function (data) {
          if (!keys(data, ['job']) || typeof data.job !== 'string' || !/^[a-f0-9]{12}$/.test(data.job)) throw new Error('任务编号未核实');
          status.job = data.job; status.phase = 'preparing'; poll();
        }).catch(function () { uncertain('视频准备提交结果未核实；请重接原任务，页面不会重复提交。'); });
        return true;
      },
      attachMedia: function (stop) { if (status.phase !== 'ready' || !status.wanted || stopMedia || typeof stop !== 'function') return false; stopMedia = stop; return true; },
      stop: stop, leave: stop,
      retry: function () {
        status.wanted = false; ready = null;
        if (!detach()) return Promise.resolve(false);
        if (status.playbackId) return release();
        if (status.job) { status.polls = 0; status.phase = 'preparing'; poll(); notify(); }
        return Promise.resolve(false);
      },
      reconnect: function (jobId) {
        if (status.phase !== 'unknown' || status.playbackId || status.job || typeof jobId !== 'string' || !/^[a-f0-9]{12}$/.test(jobId)) return false;
        status.job = jobId; status.wanted = false; ready = null; status.polls = 0; status.phase = 'preparing'; poll(); notify(); return true;
      }
    };
  }

  window.renderImageSorterWorkflow = function (root, ctx) {
    var h = ctx.h, api = ctx.api, post = ctx.post, s = ctx.state;
    if (!s.selected) s.selected = new Set();
    if (!s.weights) s.weights = [];
    if (!s.items) s.items = [];
    if (!s.folder) s.folder = '';
    if (!s.page) s.page = 1;
    if (!s.outputOptions) s.outputOptions = { kind: s.outputKind || 'image', format: s.outputFormat || 'jpg', quality: '90', max_width: '0', max_height: '0', video_crf: '23' };
    var page = h('div', { class: 'image-sorter-workflow' });
    var notice = h('div', { class: 'is-notice small', role: 'status', 'aria-live': 'polite' });
    var body = h('div'), jobHost = h('div'), receiptHost = h('div'), playbackHost = h('div', { class: 'is-playback-status small', hidden: true });
    if (s.playbackController) s.playbackController.leave();
    var playback = s.playbackController || (s.playbackController = createMediaPlayback(ctx));
    page.append(notice, playbackHost, body, jobHost, receiptHost); root.replaceChildren(page);
    var view, mountedJob = '', targetSequence = 0, dialog = null, readSequence = 0, dragSession = null, thumbnailSession = null, playerShortcut = null;
    var dragType = 'application/x-fmjj-image-sorter-refs';
    var playbackBinding = playback.bind(playbackChanged);
    function current() { return page.isConnected && ctx.isCurrent(); }
    function button(label, fn, cls, data) { return h('button', { type: 'button', class: 'btn ' + (cls || ''), onclick: fn, 'data-is': data || '' }, label); }
    function field(label, control) { return h('label', { class: 'is-field' }, h('span', {}, label), control); }
    function tell(message) { s.message = message; if (current()) notice.textContent = message; }
    function refresh() { if (typeof s.refresh === 'function') s.refresh(); }
    function locked() { return !!(s.activity || s.saving || s.saveUnknown || playback.busy()); }
    function guardWheel(el) { el.addEventListener('wheel', function () { el.blur(); }); return el; }
    function choices(values, label, value) { var el = h('select', { class: 'select', 'aria-label': label }); values.forEach(function (r) { el.appendChild(h('option', { value: r[0] }, r[1])); }); el.value = value; return guardWheel(el); }
    function number(value, label, max, min) { return guardWheel(h('input', { type: 'number', class: 'input', value: String(value), min: String(min || 0), max: String(max), step: '1', 'aria-label': label })); }
    function integer(el, label, low, high, zero) { if (!/^(0|[1-9][0-9]*)$/.test(el.value) || (Number(el.value) < low && !(zero && el.value === '0')) || Number(el.value) > high) { el.focus(); throw new Error(label + '超出允许范围'); } return Number(el.value); }
    function names(ref) { var row = s.items.find(function (r) { return r.ref === ref; }); return row ? row.name : '已失效的媒体'; }
    function plainError(prefix, error) { return prefix + '：' + (error && error.message ? error.message : '服务端未返回可核对结果') + '。请核对后重试读取。'; }
    function dialogBox(title, content, confirmLabel, confirm, danger, onClose) {
      if (!current() || dialog) return;
      var trigger = document.activeElement;
      var el = h('dialog', { class: 'is-dialog', 'aria-label': title }); dialog = el;
      var closed = false;
      var close = function () { if (closed) return; closed = true; if (onClose) onClose(); if (el.open) el.close(); el.remove(); if (dialog === el) dialog = null; if (trigger && trigger.isConnected) trigger.focus(); };
      el.addEventListener('close', close);
      var cancel = button(confirm ? '取消' : '关闭', close, '', 'dialog-cancel');
      var yes = confirm ? button(confirmLabel, function () { close(); confirm(); }, danger ? 'danger' : 'primary', 'dialog-confirm') : null;
      el.append(h('div', { class: 'row-title' }, title), content, h('div', { class: 'is-dialog-actions' }, cancel, yes));
      el.addEventListener('cancel', function (event) { event.preventDefault(); close(); });
      el.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' || (confirm && event.key === 'Enter')) { event.preventDefault(); event.stopPropagation(); close(); return; }
        if (event.key === 'Tab') { var focusable = Array.from(el.querySelectorAll('button,input,select,textarea,a[href],video[controls],[tabindex]')).filter(function (r) { return !r.disabled && r.tabIndex >= 0 && r.getClientRects().length > 0 && !r.closest('[hidden],[inert]') && getComputedStyle(r).visibility !== 'hidden'; }); if (!focusable.length) return; var first = focusable[0], last = focusable[focusable.length - 1]; if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); } else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); } }
      });
      page.appendChild(el); el.showModal(); cancel.focus(); return el;
    }
    function inputDialog(title, label, value, onConfirm) {
      var input = h('input', { class: 'input', value: value || '', 'aria-label': label });
      dialogBox(title, field(label, input), '预览计划', function () { if (input.value.trim()) onConfirm(input.value.trim()); else tell('名称不能为空，请重新输入。'); });
    }
    function clearRelative(value) {
      return typeof value === 'string' && value.length > 0 && value.length <= 32768 && value.split('/').every(function (part) { return part && part !== '.' && part !== '..' && !/[\\:\x00-\x1f\x7f]/.test(part); });
    }
    function validClearPlan(p) {
      if (!p || p.action !== 'folder_clear' || typeof p.plan_id !== 'string' || !/^[a-f0-9]{32}$/.test(p.plan_id) || p.irreversible !== true ||
          !clearRelative(p.name) || p.confirmation !== 'permanent_clear_contents' || p.non_media_policy !== 'included_explicitly' ||
          p.md5_policy !== 'commit_all_supported_media_before_delete' || !Number.isInteger(p.count) || p.count < 0 || p.count > 1000 ||
          !Array.isArray(p.items) || p.items.length !== p.count || !p.counts || p.truncated === true) return false;
      var counts = { files: 0, media_files: 0, other_files: 0, directories: 0, bytes: 0 }, ids = new Set(), names = new Set();
      for (var i = 0; i < p.items.length; i++) {
        var row = p.items[i];
        if (!row || typeof row.entry_id !== 'string' || !/^[a-f0-9]{24}$/.test(row.entry_id) || ids.has(row.entry_id) ||
            !clearRelative(row.rel) || names.has(row.rel) || ['media','other_file','directory'].indexOf(row.kind) < 0 ||
            !Number.isSafeInteger(row.size) || row.size < 0 || row.ledger_required !== (row.kind === 'media')) return false;
        ids.add(row.entry_id); names.add(row.rel);
        if (row.kind === 'directory') { if (row.size !== 0) return false; counts.directories++; }
        else { counts.files++; counts.bytes += row.size; if (!Number.isSafeInteger(counts.bytes)) return false; counts[row.kind === 'media' ? 'media_files' : 'other_files']++; }
      }
      return Object.keys(counts).every(function (key) { return Number.isSafeInteger(p.counts[key]) && p.counts[key] === counts[key]; });
    }
    function requestFolderClear() {
      if (!current() || locked() || dialog || !view || !s.data || !s.data.can_write) return;
      var target = selectedTarget(); if (!target || !target.exists || !clearRelative(target.target)) return tell('请先选择已存在的分类目录。');
      var snapshot = { data: s.data, view: view, name: target.target, folder: s.folder, targets: s.targets, sequence: targetSequence };
      function proceed() {
        var now = selectedTarget();
        if (!current() || locked() || dialog || !view || s.data !== snapshot.data || view !== snapshot.view || s.folder !== snapshot.folder ||
            s.targets !== snapshot.targets || targetSequence !== snapshot.sequence || !now || !now.exists || now.target !== snapshot.name) return tell('分类目录已变化，清空预览未开始；请重新选择。');
        requestPlan({ action: 'folder_clear', name: snapshot.name });
      }
      if (playback.hasWork()) withPlaybackStopped(proceed); else proceed();
    }
    function showClearPlan(p) {
      if (!validClearPlan(p)) return tell('永久清空范围未完整核实，不能执行；请读取原任务并核对分类目录。');
      var count = p.counts, content = h('div', {}, h('p', {}, '永久删除「' + p.name + '」内的全部已列内容，保留该分类目录本身。'),
        h('p', {}, '此操作不可恢复，不移入删除或归档目录，没有文件撤销。隐藏文件、非媒体文件和子目录均在范围内。'),
        h('p', {}, '完整清单共 ' + p.count + ' 项：' + count.files + ' 个文件（' + count.media_files + ' 个支持媒体、' + count.other_files + ' 个其它文件），' + count.directories + ' 个子目录，共 ' + count.bytes + ' 字节。'),
        h('p', {}, '先保存并核对全部支持媒体的 MD5 分类记录，再开始删除。之后取消或删除失败，已写记录仍保留；其它文件和子目录不记媒体 MD5。'));
      var list = h('ul', { class: 'is-plan-items', 'data-is': 'clear-manifest' });
      p.items.forEach(function (row) { list.appendChild(h('li', { 'data-clear-entry': row.entry_id }, row.rel + ' · ' + ({media:'支持媒体',other_file:'其它文件',directory:'子目录'})[row.kind] + ' · ' + row.size + ' 字节' + (row.ledger_required ? ' · 删除前记录 MD5' : ' · 不记录媒体 MD5'))); });
      if (!p.count) list.appendChild(h('li', {}, '目录内没有待删除成员；仍须由服务端核对目录。'));
      var understand = h('input', { type: 'checkbox', 'aria-label': '我理解此操作不可恢复，完整清单包含非媒体和隐藏内容' });
      content.append(list, h('label', {}, understand, ' 我理解此操作不可恢复，完整清单包含非媒体和隐藏内容'));
      var modal = dialogBox('永久清空确认', content, '永久删除全部内容', function () {
        if (!understand.checked || s.plan !== p || locked() || !validClearPlan(p)) return;
        s.plan = null;
        submit('execute', '/api/image-sorter/execute', { plan_id: p.plan_id, confirmed: true, irreversible_confirmation: 'permanent_clear_contents' }, { planId: p.plan_id, action: p.action, clearPlan: p, noAuto: true });
      }, true);
      if (!modal) return;
      var execute = modal.querySelector('[data-is=dialog-confirm]'); execute.disabled = true;
      understand.onchange = function () { execute.disabled = !understand.checked; };
    }
    function validClearReceipt(r, p) {
      if (!validClearPlan(p) || !r || r.action !== 'folder_clear' || r.irreversible !== true || r.can_retry !== false ||
          r.plan_id !== p.plan_id || r.name !== p.name || [true,false,null].indexOf(r.root_retained) < 0 || r.undo ||
          !Number.isSafeInteger(r.ok) || !Number.isSafeInteger(r.failed) || r.ok < 0 || r.failed < 0 || r.ok + r.failed !== p.count ||
          !Array.isArray(r.items) || r.items.length !== p.count || !r.ledger || !r.counts ||
          !Object.keys(p.counts).every(function (key) { return r.counts[key] === p.counts[key]; }) ||
          ['not_applicable','not_started','recorded','uncertain'].indexOf(r.ledger.state) < 0 ||
          r.ledger.media_files !== p.counts.media_files || !Number.isSafeInteger(r.ledger.unique_hashes) || r.ledger.unique_hashes < 0 || r.ledger.unique_hashes > r.ledger.media_files ||
          !Number.isSafeInteger(r.ledger.verified_hashes) || r.ledger.verified_hashes < 0 || r.ledger.verified_hashes > r.ledger.unique_hashes) return false;
      var media = p.counts.media_files, ledger = r.ledger;
      if ((!media && (ledger.state !== 'not_applicable' || ledger.unique_hashes !== 0 || ledger.verified_hashes !== 0)) ||
          (media && ledger.state === 'not_applicable') ||
          (ledger.state === 'recorded' && (ledger.unique_hashes < 1 || ledger.verified_hashes !== ledger.unique_hashes)) ||
          (ledger.state === 'not_started' && ledger.verified_hashes !== 0) ||
          (ledger.state === 'uncertain' && ledger.verified_hashes !== 0)) return false;
      var seen = new Set(), complete = 0;
      for (var i = 0; i < r.items.length; i++) {
        var row = r.items[i], original = p.items[i];
        if (!row || !original || row.entry_id !== original.entry_id || seen.has(row.entry_id) || row.rel !== original.rel || row.kind !== original.kind ||
            ['completed','failed','not_attempted','uncertain'].indexOf(row.status) < 0 || typeof row.deletion_verified !== 'boolean' ||
            (row.status === 'completed') !== (row.deletion_verified === true) ||
            (row.kind === 'media' ? [true,false,null].indexOf(row.classified_recorded) < 0 ||
              ledger.state === 'recorded' && row.classified_recorded !== true ||
              ledger.state === 'not_started' && row.classified_recorded !== false ||
              ledger.state === 'uncertain' && row.classified_recorded !== null : row.classified_recorded !== null)) return false;
        seen.add(row.entry_id); if (row.status === 'completed') complete++;
      }
      return complete === r.ok && (!complete || ledger.state === (media ? 'recorded' : 'not_applicable')) &&
        (r.status !== 'completed' || r.ok === p.count && r.root_retained === true && ledger.state === (media ? 'recorded' : 'not_applicable'));
    }
    function drawClearReceipt(r) {
      var states = { completed:'已完成',partial:'部分完成',cancelled:'已取消',rejected:'已拒绝',uncertain:'结果未核实',failed:'失败',not_attempted:'未执行' };
      var ledger = { not_applicable:'没有支持媒体，无需记录媒体 MD5',not_started:'MD5 记录未开始',recorded:'全部支持媒体 MD5 记录已保存并核实',uncertain:'MD5 记录结果未核实，不能断言未写入' };
      var card = h('section', { class: 'card is-receipt', 'data-is': 'receipt', 'data-plan-id': r.plan_id }, h('div', { class: 'row-title' }, '永久清空回执'),
        h('p', {}, (states[r.status] || '结果未核实') + ' · 删除已核实 ' + r.ok + ' 项，未核实完成 ' + r.failed + ' 项'),
        h('p', {}, '分类目录本身：' + (r.root_retained === true ? '已核实保留' : r.root_retained === false ? '未能保留，请人工核对' : '保留结果未核实，请人工核对')),
        h('p', { 'data-is': 'clear-ledger' }, ledger[r.ledger.state] + '；支持媒体 ' + r.ledger.media_files + ' 个，独立内容 ' + r.ledger.unique_hashes + ' 个，记录已核实 ' + r.ledger.verified_hashes + ' 个。'),
        h('p', {}, '此操作没有撤销，不会重试或自动继续清空。已记录的 MD5 保留；请先核对目录和本回执，再自行决定是否重新预览剩余内容。'), r.reason ? h('p', {}, r.reason) : null);
      r.items.forEach(function (row) { card.appendChild(h('p', { class:'small', 'data-clear-entry':row.entry_id }, row.rel + '：' + states[row.status] + '，删除' + (row.deletion_verified === true ? '已核实' : row.deletion_verified === false ? '未核实完成' : '结果未核实') + (row.kind === 'media' ? '；MD5 分类记录' + (row.classified_recorded === true ? '已核实' : row.classified_recorded === false ? '未写入' : '结果未核实') : '；不记录媒体 MD5'))); });
      receiptHost.appendChild(card);
    }

    function showPlan() {
      var p = s.plan; if (!p || locked()) return;
      if (p.action === 'folder_clear') return showClearPlan(p);
      var content = h('div', {}, h('p', {}, p.summary || '请核对以下媒体操作范围。'), h('p', {}, '共 ' + p.count + ' 项；计划约五分钟内有效。执行后以逐项回执为准；同名文件不会覆盖。'));
      var list = h('ul', { class: 'is-plan-items' });
      (p.items || []).forEach(function (r) { list.appendChild(h('li', {}, (r.name || '分类目录') + ' → ' + (r.target ? r.target + '/' : '') + (r.target_name || r.name || ''))); }); content.appendChild(list);
      var effects = { copy: '复制后源文件保留。', move: '移动后源文件离开原目录。', delete: '媒体移入工作目录的「删除」目录，可从该目录找回。', rename: '在源目录重命名媒体。', output: '生成新的媒体文件；不覆盖源文件。LIVP 和多帧 GIF 不另存静态图。', folder_create: '创建分类子目录。', folder_rename: '重命名分类目录，并核对同源设置。', folder_archive: '分类目录连同内容移入隐藏归档，可由本机人工恢复；不会永久删除。', undo: '移动、删除和改名恢复到空缺的原位置；复制和另存产物移入工作目录中的专用恢复目录。MD5 分类记录与已创建的分类目录保留。发生或可能发生变化后，不能再次撤销。' };
      content.appendChild(h('p', {}, effects[p.action] || '请核对操作范围。'));
      if (p.action === 'undo' && p.recovery_dir) content.appendChild(h('p', {}, '本次专用恢复目录：' + p.recovery_dir + '。文件仍保留在此目录，可人工核对。'));
      dialogBox(p.action === 'undo' ? '确认文件撤销' : '确认媒体计划', content, p.action === 'undo' ? '执行文件撤销' : '执行计划', function () { if (s.plan !== p || locked()) return; s.plan = null; submit('execute', '/api/image-sorter/execute', { plan_id: p.plan_id, confirmed: true }, { planId: p.plan_id, action: p.action, expectedRefs: (p.items || []).map(function (row) { return row.ref; }) }); }, ['move', 'delete', 'rename', 'folder_rename', 'folder_archive', 'undo'].indexOf(p.action) >= 0);
    }
    function acceptResult(a, result, job) {
      if (!result || (a.kind === 'scan' && (!Array.isArray(result.items) || !result.scan_id)) || (a.kind === 'plan' && (!result.plan_id || !result.action || !Array.isArray(result.items))) || (a.kind === 'md5' && !Array.isArray(result.refs)) || (a.kind === 'duplicates' && !Array.isArray(result.groups))) { s.message = '任务结果未核实；请核对原任务记录后重试读取。'; return; }
      if (a.afterPlanId && (result.after_plan_id !== a.afterPlanId || result.scan_id === a.priorScanId ||
          !/^[a-f0-9]{32}$/.test(result.scan_id) || typeof result.next_ref !== 'string' ||
          result.items.some(function (row) { return !row || typeof row.ref !== 'string' || !/^[a-f0-9]{32}:[0-9]{1,5}$/.test(row.ref) || row.ref.indexOf(result.scan_id + ':') !== 0; }) ||
          new Set(result.items.map(function (row) { return row.ref; })).size !== result.items.length ||
          (result.items.length ? !result.items.some(function (row) { return row.ref === result.next_ref; }) : result.next_ref !== ''))) {
        s.message = '原操作已结束，但续扫描结果未核实；请手动重新扫描，不会重复执行。'; return;
      }
      if (a.kind === 'scan') { s.items = result.items || []; s.scan = result; s.selected.clear(); s.page = 1; s.dateKey = ''; s.analysis = null; }
      else if (a.kind === 'plan') { if (typeof a.clearName === 'string' && (!validClearPlan(result) || result.name !== a.clearName)) { s.plan = null; s.message = '永久清空范围未完整核实，不能执行；请核对原任务与所选分类目录。'; return; } s.plan = result; }
      else if (a.kind === 'md5') { var scope = new Set(a.refs), kept = new Set(result.refs || []); s.items = s.items.filter(function (r) { return !scope.has(r.ref) || kept.has(r.ref); }); s.analysis = { summary: result.summary || '已排除已分类媒体' }; }
      else if (a.kind === 'duplicates') s.analysis = result;
      s.lastJob = job;
      if (a.afterPlanId) { s.activeRef = result.next_ref; s.focusFreshRef = result.next_ref; s.message = result.items.length ? '分类已完整核实，已重新扫描并定位下一项；继续分类仍须预览并确认新计划。' : '本轮媒体已处理完毕；原操作回执保留在下方。'; }
    }
    function attachJob() {
      var a = s.activity; if (!current() || !a || !a.job || a.finished || mountedJob === a.job) return; mountedJob = a.job;
      ctx.watchJob(jobHost, a.job, null, { cancelable: true, indeterminate: true, preserveCancelledProgress: true, preserveErrorProgress: true, clearPollErrorOnSuccess: true,
        onPollError: function (_error, retry) {
          if (s.activity !== a) return; a.pollFailed = true; a.noAuto = true;
          if (!current()) return refresh();
          view.activityCard.hidden = false;
          view.activity.replaceChildren(h('span', {}, '任务状态读取失败；操作仍保持锁定。'), button('重试读取任务状态', function () { a.pollFailed = false; retry(); sync(); }, '', 'job-retry'));
        },
        onSettled: function (job) {
          if (s.activity !== a) return; a.finished = true; a.settledStatus = job.status; s.lastJob = job;
          if (a.kind === 'execute') { a.receiptPending = true; readReceipt(a); return; }
          s.activity = null;
          if (job.status === 'done') acceptResult(a, job.result || {}, job);
          else s.message = a.afterPlanId ? '原操作已结束，但续扫描未完成；请手动重新扫描，不会重复执行。' : job.status === 'cancelled' ? '已取消；当前列表保持不变。' : '任务失败；请核对任务记录后重新读取或扫描。';
          refresh();
          if (a.kind === 'plan' && job.status === 'done' && current()) showPlan();
        } });
      // The existing watcher creates this sole header button for cancellation.
      // Observe intent before its handler, including a late or failed cancel.
      var cancel = jobHost.querySelector('.job-head button');
      if (cancel) cancel.addEventListener('click', function () { a.noAuto = true; }, true);
    }
    function submit(kind, path, payload, extra, playbackStopped) {
      if (locked()) return;
      if (!playbackStopped && playback.hasWork()) return withPlaybackStopped(function () { submit(kind, path, payload, extra, true); });
      var a = Object.assign({ kind: kind, submitted: true }, extra || {}); s.activity = a; s.plan = null; refresh();
      post(path, payload).then(function (data) {
        if (s.activity !== a) return; if (!data || typeof data.job !== 'string' || !data.job) throw new Error('任务编号未核实');
        a.job = data.job; refresh();
      }).catch(function () {
        if (s.activity !== a) return; a.unknown = true; a.noAuto = true;
        if (a.afterPlanId) { s.activity = null; s.message = '原操作已结束，但续扫描提交结果未核实；请手动重新扫描，不会重复执行。'; refresh(); return; }
        s.message = '任务提交结果未核实，已停止重复提交；请读取原计划回执或重接原任务。'; refresh(); if (a.planId) readReceipt(a);
      });
    }
    function canAdvance(a, data) {
      var refs = a.expectedRefs;
      return current() && !a.noAuto && !a.unknown && a.finished && a.settledStatus === 'done' &&
        ['copy','move','delete'].indexOf(a.action) >= 0 && (!data.action || data.action === a.action) &&
        data.status === 'completed' && Number.isInteger(data.ok) && Number.isInteger(data.failed) && data.failed === 0 &&
        Array.isArray(refs) && refs.length > 0 && refs.every(function (ref) { return typeof ref === 'string' && /^[a-f0-9]{32}:[0-9]{1,5}$/.test(ref); }) && new Set(refs).size === refs.length &&
        data.ok === refs.length && Array.isArray(data.items) && data.items.length === refs.length &&
        data.items.every(function (row, index) { return row && row.ref === refs[index] && row.status === 'completed' && row.verified === true && row.classified_recorded === true; });
    }
    function readReceipt(a) {
      a = a || s.activity; if (!a || !a.planId || a.reading) return; a.reading = true;
      api('/api/image-sorter/receipt?plan_id=' + encodeURIComponent(a.planId)).then(function (data) {
        if (s.activity !== a) return; if (!data || data.plan_id !== a.planId || ['completed','partial','cancelled','rejected','uncertain'].indexOf(data.status) < 0) throw new Error('回执格式未核实');
        if (a.action === 'folder_clear' && !validClearReceipt(data, a.clearPlan)) throw new Error('清空回执格式未核实');
        var advance = canAdvance(a, data), oldScanId = s.scan && s.scan.scan_id;
        s.receipt = data; s.selected.clear(); s.scan = null; s.items = []; s.analysis = null; s.plan = null; s.activeRef = ''; s.focusFreshRef = ''; s.message = '执行已结束，请核对逐项回执；继续操作前重新扫描。';
        if (data.action === 'undo') s.message = data.can_repreview === true ? '文件撤销未产生变化；核对回执后可重新预览，原执行计划不会重复提交。' : '文件撤销已结束，请核对逐项回执与恢复目录；MD5 分类记录保留，不能再次撤销。';
        if (data.action === 'folder_clear') s.message = '永久清空操作已结束；请核对逐项删除结果与 MD5 记录。部分完成或结果未核实时不会自动继续删除。';
        // Revoke the old rendered refs while the execute lock still holds;
        // settings reread failure must neither hide its receipt nor retain them.
        if (current() && view && s.data) { drawItems(); drawAnalysis(); }
        s.activity = null; s.data = null; s.draft = null; a.expectedRefs = null;
        if (advance) { if (!s.folder) s.targets = null; s.message = '分类已完整核实，正在只读重新扫描剩余媒体…'; submit('scan', '/api/image-sorter/scan', { after_plan_id: data.plan_id }, { afterPlanId: data.plan_id, priorScanId: oldScanId }); }
        else { s.targets = null; s.folder = ''; s.review = false; refresh(); }
        if (current()) drawReceipt();
      }).catch(function () { if (s.activity !== a) return; a.receiptPending = true; a.noAuto = true; s.message = '执行回执暂不可读，结果未核实；请重试读取，页面不会重复执行。'; refresh(); }).finally(function () { a.reading = false; });
    }
    function requestPlan(payload) {
      if (!locked() && !dialog) {
        clearDrag();
        if (['copy','move','delete'].indexOf(payload.action) >= 0 && s.scan && Array.isArray(payload.refs)) {
          var ordered = view && view.ordered || s.items, removed = new Set(payload.refs), anchor = ordered.findIndex(function (row) { return row.ref === s.activeRef; }), next = null;
          if (anchor < 0) anchor = ordered.findIndex(function (row) { return removed.has(row.ref); });
          for (var i = anchor + 1; i < ordered.length; i++) if (!removed.has(ordered[i].ref)) { next = ordered[i]; break; }
          if (!next) for (var j = anchor - 1; j >= 0; j--) if (!removed.has(ordered[j].ref)) { next = ordered[j]; break; }
          payload = Object.assign({}, payload, { next_ref: next ? next.ref : '' });
        }
        submit('plan', '/api/image-sorter/plan', payload, payload.action === 'folder_clear' ? { clearName: payload.name } : null);
      }
    }
    function scan() {
      if (locked() || !view) return;
      try { var n = view.sample.value ? integer(view.sample, '抽样数量', 1, 2000) : null;
        s.kind = view.kind.value; s.q = view.search.value; s.sortOrder = view.sort.value;
        var payload = { kind: s.kind, keyword: s.q, limit: 2000, sort_order: s.sortOrder, review_target: view.review.checked ? s.folder : '' };
        if (view.review.checked && !s.folder) throw new Error('请先进入需要复检的分类目录');
        if (n !== null) payload.sample_size = n;
        submit('scan', '/api/image-sorter/scan', payload);
      } catch (error) { tell(error.message); }
    }
    function analysis(kind) { var refs = s.selected.size ? Array.from(s.selected) : s.items.map(function (r) { return r.ref; }); if (!refs.length) return tell('请先扫描媒体。'); var payload = { refs: refs }; if (kind === 'duplicates') payload.keep_rule = view.keep.value; submit(kind, '/api/image-sorter/' + (kind === 'md5' ? 'md5-filter' : 'duplicates'), payload, { refs: refs }); }
    function preview(item, shortcut) {
      if (locked() || dialog || shortcut && !shortcutUnchanged(shortcut)) return;
      var livePhoto = /\.livp$/i.test(item.name);
      function previewImage(item) {
        var stopped = false, sequence = 0, image = null, ready = false, drag = null;
        var scale = 1, panX = 0, panY = 0, mode = 'fit', scanAtOpen = s.scan;
        var listeners = [], observer = null, resize = null;
        var status = h('p', { class: 'small', role: 'status', 'aria-live': 'polite', 'data-is': 'image-preview-status' }, '正在读取预览…');
        var viewport = h('div', { class: 'is-image-viewport', tabindex: '0', role: 'group', 'aria-label': '图片预览，滚轮或加减号缩放，方向键平移，F 适应画面，1 预览百分之百', 'data-is': 'image-preview-viewport' });
        var zoomLabel = h('span', { class: 'small', 'data-is': 'image-preview-scale' });
        var fitButton = button('适应画面', function () { fit(); }, '', 'image-preview-fit');
        var actualButton = button('预览 100%', function () { zoom(1); }, '', 'image-preview-actual');
        var outButton = button('缩小', function () { zoom(scale / 1.25); }, '', 'image-preview-out');
        var inButton = button('放大', function () { zoom(scale * 1.25); }, '', 'image-preview-in');
        var retry = button('重试读取', load, '', 'image-preview-retry'); retry.hidden = true;
        var content = h('div', { class: 'is-image-view' }, h('p', {}, item.name),
          h('div', { class: 'toolbar is-image-controls' }, fitButton, actualButton, outButton, inButton, zoomLabel),
          viewport, status, retry, h('p', { class: 'small' }, '滚轮或按钮缩放，拖动或触摸平移；聚焦图片后可用加减号和方向键。100% 按预览图像素显示，非原图像素。'));
        var modal = dialogBox('图片预览', content, null, null, false, function () { dispose(); if (playerShortcut && playerShortcut.modal === modal) playerShortcut = null; if (playbackHost.parentNode !== page) page.insertBefore(playbackHost, body); playback.stop(); });
        function alive() { return !stopped && current() && modal && modal.isConnected && dialog === modal && s.scan === scanAtOpen; }
        function controls() { [fitButton, actualButton, outButton, inButton].forEach(function (el) { el.disabled = !ready; }); }
        function listen(el, type, fn, options) { el.addEventListener(type, fn, options); listeners.push(function () { el.removeEventListener(type, fn, options); }); }
        function endDrag(event) {
          if (drag && event && event.pointerId !== drag.id) return;
          var previous = drag; drag = null; viewport.classList.remove('is-dragging');
          if (previous) { try { if (viewport.hasPointerCapture(previous.id)) viewport.releasePointerCapture(previous.id); } catch (_error) {} }
        }
        function paint() {
          if (!alive() || !ready || !image) return;
          var w = viewport.clientWidth, height = viewport.clientHeight;
          var maxX = Math.max(0, (image.naturalWidth * scale - w) / 2), maxY = Math.max(0, (image.naturalHeight * scale - height) / 2);
          panX = Math.max(-maxX, Math.min(maxX, panX)); panY = Math.max(-maxY, Math.min(maxY, panY));
          image.style.transform = 'translate(' + (w / 2 - image.naturalWidth * scale / 2 + panX) + 'px,' + (height / 2 - image.naturalHeight * scale / 2 + panY) + 'px) scale(' + scale + ')';
          zoomLabel.textContent = Math.round(scale * 1000) / 10 + '% · ' + image.naturalWidth + ' × ' + image.naturalHeight;
        }
        function fit() {
          if (!alive() || !ready || !image) return;
          mode = 'fit'; panX = panY = 0;
          scale = Math.min(1, Math.max(1, viewport.clientWidth - 16) / image.naturalWidth, Math.max(1, viewport.clientHeight - 16) / image.naturalHeight); paint();
        }
        function zoom(value, x, y) {
          if (!alive() || !ready || !Number.isFinite(value)) return;
          var next = Math.max(0.05, Math.min(8, value)), ratio = next / scale;
          panX = (x || 0) - ((x || 0) - panX) * ratio; panY = (y || 0) - ((y || 0) - panY) * ratio;
          scale = next; mode = 'manual'; paint();
        }
        function releaseImage() {
          ready = false; endDrag();
          if (image) { image.onload = image.onerror = null; image.removeAttribute('src'); image.remove(); image = null; }
          controls(); zoomLabel.textContent = '';
        }
        function load() {
          if (!alive()) return;
          releaseImage(); var generation = ++sequence; retry.hidden = true; status.textContent = '正在读取预览…';
          var next = h('img', { alt: item.name + '的预览', draggable: false, class: 'is-image-pixels' }); image = next; next.hidden = true;
          next.onload = function () {
            if (!alive() || generation !== sequence || image !== next) return;
            if (!next.naturalWidth || !next.naturalHeight) return next.onerror();
            ready = true; next.hidden = false; controls(); fit(); status.textContent = '预览已就绪；缩放和平移仅影响本窗口。';
          };
          next.onerror = function () {
            if (!alive() || generation !== sequence || image !== next) return;
            releaseImage(); status.textContent = '预览读取失败，请重试读取；仍失败时请关闭后核对媒体格式与依赖。'; retry.hidden = false;
          };
          viewport.appendChild(next); next.src = ctx.withToken('/api/image-sorter/preview?ref=' + encodeURIComponent(item.ref));
        }
        function dispose() {
          if (stopped) return; stopped = true; sequence++; releaseImage();
          listeners.forEach(function (remove) { remove(); }); listeners = [];
          if (observer) observer.disconnect(); if (resize) resize.disconnect();
        }
        if (!modal) { dispose(); return; }
        listen(viewport, 'wheel', function (event) {
          if (!alive() || !ready || !Number.isFinite(event.deltaY)) return; event.preventDefault();
          var rect = viewport.getBoundingClientRect(), unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? viewport.clientHeight : 1;
          zoom(scale * Math.exp(-Math.max(-600, Math.min(600, event.deltaY * unit)) * 0.002), event.clientX - rect.left - viewport.clientWidth / 2, event.clientY - rect.top - viewport.clientHeight / 2);
        }, { passive: false });
        listen(viewport, 'pointerdown', function (event) {
          if (!alive() || !ready || drag || event.isPrimary === false || event.button !== 0) return;
          event.preventDefault(); viewport.focus({ preventScroll: true }); drag = { id: event.pointerId, x: event.clientX, y: event.clientY, panX: panX, panY: panY };
          try { viewport.setPointerCapture(event.pointerId); } catch (_error) {} viewport.classList.add('is-dragging');
        });
        listen(viewport, 'pointermove', function (event) {
          if (!alive() || !ready || !drag || event.pointerId !== drag.id) return;
          panX = drag.panX + event.clientX - drag.x; panY = drag.panY + event.clientY - drag.y; mode = 'manual'; paint();
        });
        ['pointerup', 'pointercancel', 'lostpointercapture'].forEach(function (type) { listen(viewport, type, endDrag); });
        listen(viewport, 'keydown', function (event) {
          if (!alive() || !ready || event.isComposing || event.altKey || event.ctrlKey || event.metaKey) return;
          if (event.key === '+' || event.key === '=') zoom(scale * 1.25);
          else if (event.key === '-' || event.key === '_') zoom(scale / 1.25);
          else if (event.key === 'f' || event.key === 'F' || event.key === '0') fit();
          else if (event.key === '1') zoom(1);
          else if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].indexOf(event.key) >= 0) { panX += event.key === 'ArrowLeft' ? 40 : event.key === 'ArrowRight' ? -40 : 0; panY += event.key === 'ArrowUp' ? 40 : event.key === 'ArrowDown' ? -40 : 0; mode = 'manual'; paint(); }
          else return;
          event.preventDefault(); event.stopPropagation();
        });
        function resized() { if (!alive()) return; if (mode === 'fit') fit(); else paint(); }
        if (typeof ResizeObserver === 'function') { resize = new ResizeObserver(resized); resize.observe(viewport); } else listen(window, 'resize', resized);
        observer = new MutationObserver(function () { if (!current() || !modal.isConnected || s.scan !== scanAtOpen) dispose(); }); observer.observe(root, { childList: true, subtree: true });
        controls(); load(); return modal;
      }
      if (item.is_image && !livePhoto) return previewImage(item);
      var content = h('div', {}, h('p', {}, item.name), h('p', { class: 'small' }, livePhoto ? '可查看首帧或播放实况视频；是否能够播放取决于浏览器支持的格式。' : item.is_image ? '图片 / GIF 显示安全首帧预览。' : '可查看首帧或打开视频播放器；是否能够播放取决于浏览器支持的格式。'));
      var img = h('img', { alt: item.name + '的首帧预览', src: ctx.withToken('/api/image-sorter/preview?ref=' + encodeURIComponent(item.ref)) }); img.onerror = function () { img.replaceWith(h('p', {}, '预览读取失败；请关闭后重试，或核对格式与依赖。')); }; content.appendChild(img);
      var modal = dialogBox('媒体预览', content, null, null, false, function () { img.onerror = null; img.removeAttribute('src'); if (playerShortcut && playerShortcut.modal === modal) playerShortcut = null; if (playbackHost.parentNode !== page) page.insertBefore(playbackHost, body); playback.stop(); });
      if (!modal || item.is_image && !livePhoto) return modal;
      function startPlayback(autoPlay) {
        if (locked() || playback.hasWork() || !current() || dialog !== modal || shortcut && !shortcutUnchanged(shortcut)) return;
        open.disabled = true;
        if (!playback.start(item.ref, function (result) {
          if (shortcut && !shortcutUnchanged(shortcut)) return false;
          return mountVideo(item, content, modal, result, shortcut, autoPlay);
        })) open.disabled = false;
      }
      var open = button('打开视频播放器', function () { startPlayback(false); }, '', 'playback-open');
      content.appendChild(h('div', { class: 'toolbar' }, open));
      content.appendChild(playbackHost);
      if (shortcut) startPlayback(true);
      return modal;
    }

    function playbackChanged() {
      if (!current()) return;
      var state = playback.status; playbackHost.replaceChildren();
      if (state.message) playbackHost.appendChild(h('span', { role: 'status', 'aria-live': 'polite' }, state.message));
      if (state.phase === 'submitting' || state.phase === 'preparing' || state.phase === 'releasing') playbackHost.appendChild(h('div', { class: 'progress is-indeterminate', 'aria-label': '视频准备与释放状态' }, h('i', { style: 'width:35%' })));
      if (state.phase === 'unknown') {
        if (state.playbackId || state.job) playbackHost.appendChild(button(state.playbackId ? '重试核对视频释放' : '重试读取原播放任务', function () { playback.retry(); }, '', 'playback-retry'));
        else {
          var input = h('input', { class: 'input', 'aria-label': '原播放准备任务编号', maxlength: '12', placeholder: '原播放准备任务编号' });
          playbackHost.append(input, button('重接原播放任务', function () { if (!playback.reconnect(input.value.trim())) tell('请填写有效的本次原播放准备任务编号。'); }, '', 'playback-reconnect'));
        }
      }
      playbackHost.hidden = !playbackHost.childNodes.length;
      if (dialog) { var open = dialog.querySelector('[data-is=playback-open]'); if (open) open.disabled = state.phase !== 'idle'; }
      sync();
    }
    function withPlaybackStopped(action) {
      if (!playback.hasWork()) return action();
      var scan = s.scan, data = s.data;
      playback.stop().then(function (ok) {
        if (!current()) return;
        if (!ok) return tell('视频释放尚未核实，操作未开始；请在播放状态中重试核对。');
        if (s.scan !== scan || s.data !== data || locked()) return tell('媒体状态已变化，请核对后重新选择操作。');
        action();
      });
    }
    function mountVideo(item, content, modal, result, shortcut, autoPlay) {
      if (!current() || !modal.isConnected || dialog !== modal || playback.status.ref !== item.ref || !playback.status.wanted || shortcut && !shortcutUnchanged(shortcut)) return false;
      var video = h('video', { class: 'is-playback-video', controls: true, playsinline: true, preload: 'metadata', 'aria-label': item.name + '的视频播放器' });
      var state = h('p', { class: 'small', role: 'status', 'aria-live': 'polite' }, '点击视频控件播放；浏览器不能解码时仍可查看首帧。关闭播放器后才会释放文件。');
      var host = h('div', { class: 'is-playback-view' }, video, state), session = null, pendingPlay = false;
      var scope = shortcut || shortcutContext(item);
      function allowed() { return !!(session && playerShortcut === session && current() && !locked() && modal.isConnected && dialog === modal && host.isConnected && playback.status.phase === 'ready' && playback.status.ref === item.ref && playback.status.playbackId === result.playback_id && playback.status.wanted && shortcutUnchanged(scope)); }
      function toggle() {
        if (!allowed() || pendingPlay) return false;
        try {
          if (video.paused || video.ended) {
            pendingPlay = true;
            Promise.resolve(video.play()).then(function () { if (allowed()) state.textContent = '视频播放中；可使用视频控件或播放快捷键暂停。'; }).catch(function () {
              if (allowed()) { state.textContent = '浏览器未能开始播放，请使用视频控件重试或关闭播放器。'; tell(state.textContent); }
            }).finally(function () { pendingPlay = false; });
          } else { video.pause(); state.textContent = '视频已暂停；文件仍由播放器占用，关闭后核对释放。'; }
        } catch (_error) { if (allowed()) { tell('视频播放控制失败，请关闭播放器后重新准备。'); playback.stop(); } return false; }
        return true;
      }
      function failed() { if (!current() || !modal.isConnected || !playback.status.wanted) return; tell('视频播放失败：格式无法解码或读取已停止，请关闭播放器后重新扫描。'); playback.stop(); }
      video.addEventListener('error', failed);
      if (!playback.attachMedia(function () {
        if (playerShortcut === session) playerShortcut = null;
        host.removeEventListener('keydown', playbackKey); video.removeEventListener('error', failed); video.pause(); video.removeAttribute('src'); video.load(); host.remove(); return true;
      })) { video.removeEventListener('error', failed); return false; }
      content.appendChild(host);
      video.src = ctx.withToken('/api/image-sorter/playback/file?playback_id=' + encodeURIComponent(result.playback_id));
      video.load();
      if (item.kind === 'video' && item.is_image === false && scope && shortcutUnchanged(scope)) {
        session = { modal: modal, host: host, scope: scope, toggle: toggle };
        playerShortcut = session; host.setAttribute('data-is', 'playback-shortcut-target'); host.setAttribute('role', 'group'); host.setAttribute('aria-label', item.name + '的播放快捷键区域'); host.tabIndex = 0;
        host.addEventListener('keydown', playbackKey);
        if (autoPlay) requestAnimationFrame(function () { if (allowed()) { host.focus(); toggle(); } });
      }
      return true;
    }

    function metadata(item) {
      if (!current() || locked() || dialog) return;
      var stopped = false, sequence = 0, copyPending = false, snapshot = null, scanAtOpen = s.scan, observer = null;
      var urls = new Map(), infoHost = h('div'), controlsHost = h('div', { class: 'toolbar is-metadata-controls' });
      var status = h('p', { class: 'small', role: 'status', 'aria-live': 'polite', 'data-is': 'metadata-status' }, '正在读取媒体信息…');
      var fallback = h('textarea', { class: 'input is-metadata-copy', readonly: true, hidden: true, 'aria-label': '媒体信息复制文本', 'data-is': 'metadata-copy-text' });
      var copyButton = button('复制全部', copyAll, '', 'metadata-copy');
      var txtButton = button('导出 TXT', function () { exportInfo('txt'); }, '', 'metadata-txt');
      var jsonButton = button('导出 JSON', function () { exportInfo('json'); }, '', 'metadata-json');
      var retry = button('重试读取', load, '', 'metadata-retry'); retry.hidden = true;
      controlsHost.append(copyButton, txtButton, jsonButton);
      var content = h('div', { class: 'is-metadata-view' }, h('p', {}, item.name), infoHost, status, controlsHost, fallback, retry);
      var el = dialogBox('媒体信息', content, null, null, false, dispose);
      function alive() { return !stopped && current() && el && el.isConnected && dialog === el && s.scan === scanAtOpen; }
      function controls() { copyButton.disabled = !snapshot || copyPending; txtButton.disabled = jsonButton.disabled = !snapshot; }
      function revoke(url) { if (!urls.has(url)) return; clearTimeout(urls.get(url)); urls.delete(url); try { URL.revokeObjectURL(url); } catch (_error) {} }
      function dispose() {
        if (stopped) return; stopped = true; sequence++; snapshot = null; copyPending = false; fallback.value = '';
        Array.from(urls.keys()).forEach(revoke); if (observer) observer.disconnect(); controls();
      }
      function publicInfo(data) {
        var value = data && data.info, allowed = ['格式','分辨率','文件大小','创建时间','修改时间','拍摄时间','编码','帧率','时长','码率','制造商','相机型号','镜头型号','ISO','光圈','曝光时间','焦距'];
        if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('媒体信息格式无法核对');
        var result = Object.create(null);
        Object.keys(value).forEach(function (key) {
          var part = value[key];
          if (allowed.indexOf(key) < 0 || part !== null && typeof part !== 'string' && typeof part !== 'boolean' && (typeof part !== 'number' || !Number.isFinite(part))) throw new Error('媒体信息格式无法核对');
          if (typeof part === 'string' && (part.length > 4096 || /[A-Za-z]:[\\/]|\\\\|^\s*\//.test(part) || /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(part))) throw new Error('媒体信息包含不能公开的内容');
          result[key] = part;
        });
        return Object.freeze(result);
      }
      function valueText(value) { return value === null ? '—' : typeof value === 'string' ? (value === '' ? '""' : value) : JSON.stringify(value); }
      function textInfo() { return Object.keys(snapshot).map(function (key) { return key + '：' + valueText(snapshot[key]); }).join('\n') + '\n'; }
      function copyFallback() { if (!alive() || !snapshot) return; fallback.value = textInfo(); fallback.hidden = false; fallback.focus(); fallback.select(); status.textContent = '复制未成功：浏览器未允许访问剪贴板。可在文本框中全选复制，或导出文件。'; }
      function copyAll() {
        if (!alive() || !snapshot || copyPending) return;
        if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') return copyFallback();
        var generation = sequence, copied = snapshot;
        function sameCopy() { return alive() && sequence === generation && snapshot === copied; }
        copyPending = true; controls();
        try { Promise.resolve(navigator.clipboard.writeText(textInfo())).then(function () { if (sameCopy()) { fallback.hidden = true; fallback.value = ''; status.textContent = '媒体信息已复制。'; } }).catch(function () { if (sameCopy()) copyFallback(); }).finally(function () { if (sameCopy()) { copyPending = false; controls(); } }); }
        catch (_error) { if (sameCopy()) { copyPending = false; controls(); copyFallback(); } }
      }
      function exportName(extension) {
        var leaf = String(item.name || '媒体').split(/[\\/]/).pop().replace(/[<>:"/\\|?*\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]/g, '_').replace(/[. ]+$/g, '');
        return '媒体信息_' + (Array.from(leaf).slice(0, 80).join('') || '媒体') + '.' + extension;
      }
      function exportInfo(format) {
        if (!alive() || !snapshot) return;
        var url = null, link = null;
        try {
          var body = format === 'json' ? JSON.stringify(snapshot, null, 2) + '\n' : textInfo();
          url = URL.createObjectURL(new Blob([body], { type: format === 'json' ? 'application/json;charset=utf-8' : 'text/plain;charset=utf-8' }));
          urls.set(url, setTimeout(function () { revoke(url); }, 1000));
          link = h('a', { href: url, download: exportName(format), hidden: true }); content.appendChild(link); link.click();
          status.textContent = '已请求浏览器导出 ' + format.toUpperCase() + '；请在浏览器中核对文件。';
        } catch (_error) { if (url) revoke(url); if (alive()) status.textContent = '导出未成功：浏览器未能创建文件。可复制全部信息或稍后重试。'; }
        finally { if (link) link.remove(); }
      }
      function load() {
        if (!alive()) return; var generation = ++sequence; snapshot = null; copyPending = false; controls(); fallback.hidden = true; fallback.value = ''; retry.hidden = true; infoHost.replaceChildren(); status.textContent = '正在读取媒体信息…';
        api('/api/image-sorter/metadata?ref=' + encodeURIComponent(item.ref)).then(function (data) {
          if (!alive() || sequence !== generation) return; snapshot = publicInfo(data); var keys = Object.keys(snapshot);
          if (!keys.length) { snapshot = null; status.textContent = '当前媒体没有可显示的信息，可重试读取。'; retry.hidden = false; controls(); return; }
          var dl = h('dl', { class: 'is-metadata' }); keys.forEach(function (key) { var value = snapshot[key]; dl.append(h('dt', {}, key), h('dd', {}, value === null ? '—' : value === '' ? '（空文本）' : String(value))); });
          infoHost.replaceChildren(dl); status.textContent = '可复制或导出本窗口显示的媒体信息。'; controls();
        }).catch(function () { if (!alive() || sequence !== generation) return; snapshot = null; controls(); status.textContent = '媒体信息读取失败：返回内容暂不可用，请重试读取；仍失败时请关闭后重新扫描。'; retry.hidden = false; });
      }
      if (!el) { dispose(); return; }
      observer = new MutationObserver(function () { if (!current() || !el.isConnected || s.scan !== scanAtOpen) dispose(); }); observer.observe(root, { childList: true, subtree: true });
      controls(); load();
    }
    function drawReceipt() {
      receiptHost.replaceChildren(); var r = s.receipt; if (!r) return;
      if (r.action === 'folder_clear') return drawClearReceipt(r);
      var labels = { completed: '已完成', partial: '部分完成', cancelled: '已取消', rejected: '已拒绝', uncertain: '结果未核实', failed: '失败', not_attempted: '未执行' };
      var card = h('section', { class: 'card is-receipt', 'data-is': 'receipt', 'data-plan-id': r.plan_id }, h('div', { class: 'row-title' }, '实际执行回执'), h('p', {}, labels[r.status] + ' · 已核实完成 ' + r.ok + ' 项，未完成 ' + r.failed + ' 项'), r.reason ? h('p', {}, r.reason) : null);
      (r.items || []).forEach(function (row) { card.appendChild(h('p', { class: 'small' }, (row.name || '分类目录') + (row.target_name ? ' → ' + row.target_name : '') + '：' + (labels[row.status] || '待核对') + (row.verified ? '，写后已核实' : '，写后未核实') + (r.action !== 'undo' && row.classified_recorded === false ? '，分类记录未写入' : ''))); });
      function undoButton(label, originalId) {
        var previewUndo = button(label, function () { if (s.receipt === r && !locked() && !s.plan) requestPlan({ action: 'undo', original_plan_id: originalId }); }, '', 'undo-preview');
        previewUndo.disabled = locked() || !!s.plan; card.appendChild(h('div', { class: 'toolbar' }, previewUndo));
      }
      if (r.action === 'undo') {
        card.appendChild(h('p', { class: 'small' }, '本次仅撤销文件变化；MD5 分类记录和已创建的分类目录保留。'));
        if (r.recovery_dir) card.appendChild(h('p', { class: 'small' }, '产物恢复目录：' + r.recovery_dir + '。文件保留，可人工核对。'));
        if (r.can_repreview === true && r.original_plan_id) {
          card.appendChild(h('p', { class: 'small' }, '未产生文件或目录变化；可重新预览文件撤销，原执行计划不会再次提交。'));
          undoButton('重新预览文件撤销', r.original_plan_id);
        } else card.appendChild(h('p', { class: 'small' }, '已发生或可能发生变化，不能再次撤销；请以本回执和实际目录为准。'));
      } else if (r.undo) {
        card.appendChild(h('p', { class: 'small' }, r.undo.reason || '文件撤销仅在本次服务的完整成功回执上可用。'));
        if (r.undo.available === true) undoButton('预览文件撤销', r.plan_id);
      }
      receiptHost.appendChild(card);
    }
    function refreshTargets(folder) {
      if (!view || locked()) return; clearDrag(); var sequence = ++targetSequence; view.folderNote.textContent = '正在读取分类目录…';
      api('/api/image-sorter/targets?folder=' + encodeURIComponent(folder)).then(function (data) { if (!current() || sequence !== targetSequence) return; s.folder = data.folder || ''; s.targets = data.targets || []; drawTargets(); }).catch(function (error) { if (!current() || sequence !== targetSequence) return; view.folderNote.replaceChildren(h('span', {}, plainError('分类目录读取失败', error)), button('重试读取目录', function () { refreshTargets(folder); })); });
    }
    function drawTargets() {
      if (!view) return; var targets = s.targets || [], old = view.target.value; view.target.replaceChildren();
      if (s.folder) view.target.appendChild(h('option', { value: s.folder }, '当前目录：' + s.folder));
      targets.forEach(function (row) { view.target.appendChild(h('option', { value: row.target }, row.name + (row.exists ? '' : '（执行时创建）'))); });
      if (Array.from(view.target.options).some(function (el) { return el.value === old; })) view.target.value = old;
      view.dropTargets.replaceChildren();
      var quickTargets = targets.slice(0, 9), chosen = selectedTarget();
      if (chosen && chosen.target && !quickTargets.some(function (row) { return row.target === chosen.target; })) quickTargets.push(chosen);
      quickTargets.forEach(function (row, index) {
        var targetButton = button((index < 9 && row === targets[index] ? (index + 1) + ' · ' : '所选 · ') + row.name, function () { classify(row, operationRefs()); }, '', 'drop-target');
        targetButton.setAttribute('aria-label', '分类到 ' + row.target);
        targetButton.title = '按已保存的复制或移动方式预览分类计划；可拖入当前列表媒体。';
        targetButton.dataset.target = row.target;
        wireDropTarget(targetButton, row); view.dropTargets.appendChild(targetButton);
      });
      view.folderNote.textContent = '当前分类目录：' + (s.folder || '工作目录') + '；浏览与复检不会修改源目录设置。'; sync();
    }
    function selectedTarget() { var value = view.target.value; if (!value) return null; var row = (s.targets || []).concat(s.data.targets || []).find(function (r) { return r.target === value; }); return row || (s.folder === value ? { target: value, name: value.split('/').pop(), exists: true, builtin: false } : null); }
    function semanticTarget(key) {
      var rows = s.data && Array.isArray(s.data.targets) ? s.data.targets.filter(function (row) {
        return row && row.semantic_key === key;
      }) : [];
      if (rows.length !== 1) return null;
      var row = rows[0];
      return row.builtin === true && typeof row.target === 'string' && row.target.length > 0 &&
        row.target === row.name && !/[\\/]/.test(row.target) && row.target !== '.' && row.target !== '..' ? row : null;
    }
    function sync() {
      if (!current() || !view) return; var lock = locked(), refsReady = !!s.scan && s.selected.size > 0, target = selectedTarget();
      view.inputs.forEach(function (el) { el.disabled = lock; });
      view.grouping.disabled = lock || !s.scan || !Array.isArray(s.scan.date_groups);
      view.dateTree.querySelectorAll('button').forEach(function (el) { el.disabled = lock; });
      view.selected.textContent = '已选 ' + s.selected.size + ' 个';
      view.copy.disabled = view.move.disabled = view.output.disabled = lock || !refsReady || !view.target.value || !s.data.can_write;
      view.remove.disabled = lock || !refsReady || !s.data.can_write; view.rename.disabled = lock || !s.scan || s.selected.size !== 1;
      view.md5.disabled = view.duplicates.disabled = lock || !s.scan || !s.items.length;
      view.compare.disabled = lock || comparison().length !== 2;
      view.open.disabled = lock || !target || !target.exists;
      view.folderRename.disabled = view.folderArchive.disabled = lock || !target || target.builtin || !target.exists;
      view.folderClear.disabled = lock || !s.data.can_write || !target || !target.exists || !clearRelative(target.target);
      view.create.disabled = lock || !s.data.can_write; view.up.disabled = lock || !s.folder; view.home.disabled = lock || !s.folder;
      view.save.disabled = lock; view.reread.disabled = !!(s.activity || s.saving);
      if (view.customKeys) {
        view.customKeys.disabled = lock || !view.shortcutValid;
        view.shortcutsSave.disabled = view.shortcutsReset.disabled = lock || !view.shortcutValid;
      }
      if (view.librarySave) {
        view.librarySave.disabled = lock || !view.libraryEditable;
        view.libraryControls.forEach(function (el) { el.disabled = lock || !view.libraryEditable; });
        view.libraryResets.forEach(function (el) { el.disabled = lock || !view.libraryAvailable; });
      }
      view.confirmPlan.disabled = lock || !s.plan;
      view.dropTargets.querySelectorAll('button').forEach(function (el) { el.disabled = lock || !s.scan || !operationRefs().length || !s.data.can_write; });
      if (view.current) drawCurrent();
      view.activity.replaceChildren(); var a = s.activity;
      if (s.saving) view.activity.appendChild(h('span', {}, '正在保存媒体设置…'));
      if (s.saveUnknown) view.activity.appendChild(h('span', {}, '保存结果未核实；请重新读取设置后核对。'));
      if (a && !a.job && !a.unknown) view.activity.appendChild(h('span', {}, '正在提交任务…'));
      if (a && a.job && a.pollFailed && !a.finished) view.activity.appendChild(button('重试读取任务状态', function () { a.pollFailed = false; mountedJob = ''; attachJob(); sync(); }, '', 'job-retry'));
      if (a && a.unknown) {
        view.activity.appendChild(h('span', {}, '任务提交结果未核实；不会重复提交。'));
        var reconnect = h('input', { class: 'input', 'aria-label': '原任务编号', placeholder: '仅填写本次原任务编号' });
        view.activity.append(reconnect, button('重接原任务', function () { if (!/^[A-Za-z0-9_-]{1,80}$/.test(reconnect.value)) return tell('请填写有效的原任务编号。'); a.job = reconnect.value; a.unknown = false; a.finished = false; refresh(); }));
      }
      if (a && a.planId && (a.receiptPending || a.unknown)) view.activity.appendChild(button('重试读取执行回执', function () { readReceipt(a); }, '', 'receipt-retry'));
      view.activityCard.hidden = !view.activity.childNodes.length;
    }
    function comparison() { if (s.selected.size !== 2 || !window.MediaCompare) return []; var pair = s.items.filter(function (r) { return s.selected.has(r.ref); }); return pair.length === 2 && pair.every(window.MediaCompare.canPreview) ? pair : []; }
    function operationRefs() {
      var known = new Set(s.items.map(function (row) { return row.ref; }));
      var refs = s.selected.size ? Array.from(s.selected) : (known.has(s.activeRef) ? [s.activeRef] : []);
      return refs.length > 0 && refs.length <= 200 && refs.every(function (ref) { return known.has(ref); }) ? refs : [];
    }
    function classify(target, refs) {
      if (!current() || locked() || dialog || !s.scan || !s.data.can_write || !refs.length) return;
      if (!(s.targets || []).some(function (row) { return row.target === target.target; }) && (!s.folder || s.folder !== target.target) &&
          target !== semanticTarget('default') && target !== semanticTarget('favorite')) return;
      var mode = s.data.settings && s.data.settings.file_operation_mode;
      if (mode !== 'copy' && mode !== 'move') return tell('分类方式未核实，请重新读取媒体设置。');
      view.target.value = target.target;
      requestPlan({ action: mode, refs: refs.slice(), target: target.target });
    }
    function clearDrag() {
      dragSession = null;
      if (view && view.dropTargets) view.dropTargets.querySelectorAll('.is-drag-over').forEach(function (el) { el.classList.remove('is-drag-over'); });
    }
    function internalDrag(event, final) {
      var transfer = event.dataTransfer;
      return !!(dragSession && transfer && !locked() && !dialog && current() && s.scan === dragSession.scan && targetSequence === dragSession.targetSequence &&
        Array.from(transfer.types).length === 1 && transfer.types[0] === dragType && !transfer.files.length &&
        dragSession.refs.every(function (ref) { return s.items.some(function (row) { return row.ref === ref; }); }) &&
        (!final || transfer.getData(dragType) === dragSession.payload));
    }
    function wireDropTarget(el, target) {
      el.addEventListener('dragover', function (event) {
        if (!internalDrag(event, false) || el.disabled) return;
        event.preventDefault(); event.dataTransfer.dropEffect = s.data.settings.file_operation_mode === 'move' ? 'move' : 'copy'; el.classList.add('is-drag-over');
      });
      el.addEventListener('dragleave', function () { el.classList.remove('is-drag-over'); });
      el.addEventListener('drop', function (event) {
        event.preventDefault(); event.stopPropagation(); var valid = internalDrag(event, true) && !el.disabled;
        var refs = valid ? dragSession.refs.slice() : []; clearDrag();
        if (valid) classify(target, refs); else tell('仅支持当前扫描列表中的内部拖拽，请重新选择媒体。');
      });
    }
    function activateMedia(row, focus) {
      if (!view || !s.items.some(function (item) { return item.ref === row.ref; })) return;
      s.activeRef = row.ref;
      view.list.querySelectorAll('[data-media-ref]').forEach(function (el) {
        var active = el.dataset.mediaRef === row.ref; el.classList.toggle('is-active-media', active); el.setAttribute('aria-current', active ? 'true' : 'false'); el.tabIndex = active ? 0 : -1;
        if (active && focus) { el.focus({ preventScroll: true }); el.scrollIntoView({ block: 'nearest' }); }
      });
      sync();
    }
    function wireMediaItem(el, row) {
      if (s.focusFreshRef === row.ref) requestAnimationFrame(function () { if (current() && el.isConnected && s.activeRef === row.ref) { s.focusFreshRef = ''; activateMedia(row, true); } });
      el.dataset.mediaRef = row.ref; el.setAttribute('data-is', 'media-browser'); el.tabIndex = s.activeRef === row.ref ? 0 : -1;
      el.setAttribute('aria-current', s.activeRef === row.ref ? 'true' : 'false'); el.classList.toggle('is-active-media', s.activeRef === row.ref); el.draggable = true;
      el.addEventListener('focus', function () { activateMedia(row, false); });
      el.addEventListener('click', function (event) { if (!event.target.closest('button,input,select,textarea,a')) activateMedia(row, true); });
      el.addEventListener('dragstart', function (event) {
        if (!event.isTrusted || !current() || locked() || dialog || !s.scan || !s.data.can_write || !event.dataTransfer || event.target.closest('button,input,select,textarea,a')) { event.preventDefault(); return; }
        activateMedia(row, false);
        var refs = s.selected.has(row.ref) ? operationRefs() : [row.ref];
        if (!refs.length) { event.preventDefault(); return tell('每次请选择 1–200 个媒体。'); }
        var payload = JSON.stringify({ scan_id: s.scan.scan_id, refs: refs });
        dragSession = { scan: s.scan, targetSequence: targetSequence, refs: refs, payload: payload };
        event.dataTransfer.clearData(); event.dataTransfer.setData(dragType, payload); event.dataTransfer.effectAllowed = 'copyMove';
      });
      el.addEventListener('dragend', clearDrag);
    }
    function navigateMedia(delta) {
      if (!view || locked() || dialog || !view.ordered || !view.ordered.length) return;
      var rows = view.ordered, index = rows.findIndex(function (row) { return row.ref === s.activeRef; });
      index = Math.max(0, Math.min(rows.length - 1, Math.max(0, index) + delta));
      s.activeRef = rows[index].ref; s.page = Math.floor(index / 200) + 1; drawItems();
      requestAnimationFrame(function () { if (current()) activateMedia(rows[index], true); });
    }
    function drawCurrent() {
      var rows = view.ordered || [], row = s.items.find(function (item) { return item.ref === s.activeRef; }); view.current.replaceChildren();
      if (!row) return;
      var index = rows.findIndex(function (item) { return item.ref === row.ref; });
      var previous = button('上一项预览', function () { navigateMedia(-1); }, '', 'media-previous');
      var next = button('下一项预览', function () { navigateMedia(1); }, '', 'media-next');
      var show = button('当前首帧', function () { preview(row); }, '', 'media-preview');
      previous.disabled = locked() || index <= 0; next.disabled = locked() || index < 0 || index >= rows.length - 1; show.disabled = locked();
      view.current.append(h('span', { class: 'is-current-name' }, '当前媒体：' + row.name), previous, next, show);
    }
    function normalizeShortcut(value) {
      if (typeof value !== 'string' || !value.length || value.length > 40 || /[^\x20-\x7e]/.test(value)) throw new Error('按键格式不正确');
      var parts = value.split('+').map(function (part) { return part.trim().toUpperCase(); }), last = parts.pop();
      var aliases = { LEFT:'Left', RIGHT:'Right', UP:'Up', DOWN:'Down', DELETE:'Delete', BACKSPACE:'Backspace', SPACE:'Space', RETURN:'Return', ENTER:'Enter', HOME:'Home', END:'End', PAGEUP:'PageUp', PGUP:'PageUp', PAGEDOWN:'PageDown', PGDN:'PageDown', INSERT:'Insert', TAB:'Tab', ESC:'Escape', ESCAPE:'Escape' };
      var key = /^[A-Z0-9]$/.test(last) ? last : aliases[last] || (/^F([1-9]|1[0-9]|2[0-4])$/.test(last) ? last : null);
      var mods = { CTRL:'Ctrl', CONTROL:'Ctrl', ALT:'Alt', SHIFT:'Shift', META:'Meta', CMD:'Meta', NUM:'Num', KEYPAD:'Num', NUMPAD:'Num' }, found = parts.map(function (part) { return mods[part]; });
      if (!key || found.some(function (mod) { return !mod; }) || new Set(found).size !== found.length) throw new Error('按键格式不正确');
      return ['Ctrl','Alt','Shift','Meta','Num'].filter(function (mod) { return found.indexOf(mod) >= 0; }).concat(key).join('+');
    }
    function browserKey(value, action) {
      var key = normalizeShortcut(value);
      return action === 'play_or_keep' && key === 'Enter' ? 'Num+Enter' : key;
    }
    function browserShortcut(value, action) {
      var normalized = normalizeShortcut(value);
      if (action === 'play_or_keep' && (normalized === 'Enter' || normalized === 'Num+Enter')) return true;
      var parts = normalized.split('+'), key = parts.pop(), mods = parts.join('+');
      if (mods === 'Ctrl') return key === 'Z';
      if (mods === 'Num') return /^[0-9]$/.test(key);
      return (mods === '' || mods === 'Shift') && ['Tab','Escape','Enter'].indexOf(key) < 0 && !/^F[0-9]+$/.test(key) && !(mods === 'Shift' && /^[0-9]$/.test(key));
    }
    function eventShortcut(event) {
      if (event.getModifierState && event.getModifierState('AltGraph')) return '';
      var key = event.key, code = event.code || '', keypad = code.indexOf('Numpad') === 0;
      if (/^Numpad[0-9]$/.test(code)) key = code.slice(-1);
      else if (/^[a-z0-9]$/i.test(key)) key = key.toUpperCase();
      else key = { ArrowLeft:'Left', ArrowRight:'Right', ArrowUp:'Up', ArrowDown:'Down', ' ':'Space', Enter:keypad ? 'Enter' : 'Return', Delete:'Delete', Backspace:'Backspace', Home:'Home', End:'End', PageUp:'PageUp', PageDown:'PageDown', Insert:'Insert' }[key];
      if (!key) return '';
      return [event.ctrlKey?'Ctrl':'',event.altKey?'Alt':'',event.shiftKey?'Shift':'',event.metaKey?'Meta':'',keypad?'Num':'',key].filter(Boolean).join('+');
    }
    function shortcutContext(item) {
      if (!current() || !view || !s.scan || !/^[a-f0-9]{32}$/.test(s.scan.scan_id) || !item || item.ref !== s.activeRef ||
          typeof item.ref !== 'string' || item.ref.indexOf(s.scan.scan_id + ':') !== 0 || !/^[a-f0-9]{32}:[0-9]{1,5}$/.test(item.ref) ||
          s.items.filter(function (row) { return row.ref === item.ref; }).length !== 1 ||
          !((item.kind === 'video' && item.is_image === false) || (item.kind === 'image' && item.is_image === true))) return null;
      var target = selectedTarget() || semanticTarget('default');
      var targetRow = target && (s.targets || []).concat(s.data.targets || []).indexOf(target) >= 0 ? target : null;
      return { item: item, ref: item.ref, kind: item.kind, image: item.is_image, scan: s.scan, data: s.data, view: view, page: s.page,
        selected: Array.from(s.selected).join('\0'), target: targetRow, targetName: target && target.target, targetValue: view.target.value,
        folder: s.folder, targets: s.targets, sequence: targetSequence, ordered: view.ordered,
        revision: s.data && s.data.revision, mode: s.data && s.data.settings && s.data.settings.file_operation_mode };
    }
    function shortcutUnchanged(scope) {
      var item = scope && s.items.find(function (row) { return row.ref === scope.ref; }), now = item && shortcutContext(item);
      return !!(scope && now && item === scope.item && now.kind === scope.kind && now.image === scope.image && now.scan === scope.scan && now.data === scope.data &&
        now.view === scope.view && now.page === scope.page && now.selected === scope.selected && now.target === scope.target && now.targetName === scope.targetName &&
        now.targetValue === scope.targetValue && now.folder === scope.folder && now.targets === scope.targets && now.sequence === scope.sequence &&
        now.ordered === scope.ordered && now.revision === scope.revision && now.mode === scope.mode);
    }
    function playOrKeep() {
      var item = s.items.find(function (row) { return row.ref === s.activeRef; }), scope = shortcutContext(item);
      if (!scope) { tell('当前媒体或扫描未核实，请重新选择媒体或重新扫描。'); return true; }
      function proceed() {
        if (!shortcutUnchanged(scope) || locked() || dialog) { tell('媒体状态已变化，请核对后重新选择操作。'); return; }
        if (scope.kind === 'video') preview(item, scope);
        else { var target = selectedTarget() || semanticTarget('default'); if (target) classify(target, operationRefs()); else tell('保留目录尚未核实，请选择分类目录或重新读取媒体设置。'); }
      }
      if (playback.hasWork()) withPlaybackStopped(proceed); else proceed();
      return true;
    }
    function playbackKey(event) {
      var session = playerShortcut, origin = event.target;
      if (!session || event.defaultPrevented || event.isComposing || event.repeat || !current() || locked() || !s.customKeys || dialog !== session.modal ||
          !origin || !origin.closest || origin.closest('[data-is=playback-shortcut-target]') !== session.host ||
          origin.closest('input,textarea,select,button,a,summary,video,[role=textbox],[contenteditable]:not([contenteditable=false])') ||
          !shortcutUnchanged(session.scope) || shortcutAction(event) !== 'play_or_keep') return;
      if (session.toggle()) { event.preventDefault(); event.stopPropagation(); }
    }
    function shortcutAction(event) {
      var spec = s.data && s.data.shortcut_spec;
      if (!spec || spec.version !== 1 || spec.valid !== true || !Array.isArray(spec.actions)) return false;
      var key = eventShortcut(event), matches = spec.actions.filter(function (row) { return row.available === true && Array.isArray(row.keys) && row.keys.indexOf(key) >= 0; });
      return !key || matches.length !== 1 ? '' : matches[0].id;
    }
    function customKey(event) {
      var action = shortcutAction(event), target, refs;
      if (!action) return false;
      if (action === 'undo') {
        var receipt = s.receipt, original = receipt && (receipt.action === 'undo' ? receipt.can_repreview === true && receipt.original_plan_id : receipt.undo && receipt.undo.available === true && receipt.plan_id);
        if (original && !s.plan) requestPlan({action:'undo',original_plan_id:original});
        else tell('当前没有可预览的文件撤销；请核对原操作回执。');
        return true;
      }
      if (!s.scan) return false;
      if (action === 'play_or_keep') return playOrKeep();
      if (action === 'prev_file' || action === 'next_file') { navigateMedia(action === 'prev_file' ? -1 : 1); return true; }
      if (action === 'go_parent_folder' || action === 'enter_parent_folder_keypad') { if (s.folder) refreshTargets(s.folder.split('/').slice(0,-1).join('/')); return true; }
      if (/^enter_subfolder_[1-9]$/.test(action)) { target = (s.targets || [])[Number(action.slice(-1))-1]; if (target && target.exists) refreshTargets(target.target); return true; }
      if (/^quick_classify_[1-9]$/.test(action)) target = (s.targets || [])[Number(action.slice(-1))-1];
      else if (action === 'keep_file' || action === 'favorite_file') target = action === 'keep_file' ? selectedTarget() || semanticTarget('default') : semanticTarget('favorite');
      else if (action === 'delete_file' || action === 'quick_delete_0') { refs = operationRefs(); if (refs.length && s.data.can_write) requestPlan({action:'delete',refs:refs}); return true; }
      else return false;
      if (target) classify(target,operationRefs()); else tell('分类目录尚未核实，请重新读取媒体设置或选择有效目录。');
      return true;
    }
    function mediaKey(event) {
      if (event.defaultPrevented || event.isComposing || event.repeat || !current() || locked() || dialog || !view || (!s.fixedKeys && !s.customKeys)) return;
      var origin = event.target;
      if (!origin.closest('[data-is=media-browser]') || origin.closest('input,textarea,select,button,a,summary,video,[role=textbox],[contenteditable]:not([contenteditable=false])') || document.querySelector('dialog[open],[aria-modal=true],.media-compare')) return;
      if (s.customKeys) { if (customKey(event)) { event.preventDefault(); event.stopPropagation(); } return; }
      if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey || !s.scan) return;
      var key = event.key.toLowerCase(), keypad = event.code.indexOf('Numpad') === 0, digit = keypad && /^Numpad[0-9]$/.test(event.code) ? event.code.slice(-1) : key, target, handled = false;
      if (/^[1-9]$/.test(digit)) {
        target = (s.targets || [])[Number(digit) - 1];
        if (target) { if (keypad) { if (target.exists) refreshTargets(target.target); } else classify(target, operationRefs()); handled = true; }
      } else if ((keypad && digit === '0') || key === 'backspace') {
        if (s.folder) { refreshTargets(s.folder.split('/').slice(0, -1).join('/')); handled = true; }
      } else if (!keypad && ['0', 'w', 'delete', 'arrowup'].indexOf(key) >= 0) {
        var refs = operationRefs(); if (refs.length && s.data.can_write) { requestPlan({ action: 'delete', refs: refs }); handled = true; }
      } else if (!keypad && ['d', 's', 'arrowright', 'arrowdown', 'f'].indexOf(key) >= 0) {
        target = key === 'f' ? semanticTarget('favorite') : selectedTarget() || semanticTarget('default');
        if (target) classify(target, operationRefs());
        else tell(key === 'f' ? '收藏目录尚未核实，请重新读取媒体设置。' : '保留目录尚未核实，请选择分类目录或重新读取媒体设置。');
        handled = true;
      } else if (key === 'a' || key === 'arrowleft') { navigateMedia(-1); handled = true; }
      if (handled) { event.preventDefault(); event.stopPropagation(); }
    }
    function releaseThumbnails() {
      var session = thumbnailSession; thumbnailSession = null; if (!session) return;
      session.dead = true; session.queue = []; session.observer.disconnect();
      session.images.forEach(function (img) { img.onload = img.onerror = null; img.removeAttribute('src'); });
    }
    function beginThumbnails(cards) {
      var session = { dead: false, queue: [], loading: 0, images: [], observer: null }; thumbnailSession = session;
      function valid() { return !session.dead && thumbnailSession === session && current(); }
      function drain() {
        if (!valid()) return;
        while (session.loading < 2 && session.queue.length) {
          var record = session.queue.shift(); if (record.loading || record.done || !record.img.isConnected) continue;
          (function (entry) {
            entry.loading = true; session.loading++; entry.status.textContent = '正在读取首帧…'; entry.retry.hidden = true;
            function settled(ok) {
              if (!valid() || !entry.loading) return; entry.loading = false; session.loading--; entry.done = ok;
              entry.status.textContent = ok ? '' : '首帧暂不可读'; entry.retry.hidden = ok; drain();
            }
            entry.img.onload = function () { settled(true); }; entry.img.onerror = function () { settled(false); };
            entry.img.src = ctx.withToken('/api/image-sorter/preview?ref=' + encodeURIComponent(entry.row.ref));
          }(record));
        }
      }
      session.observer = new IntersectionObserver(function (entries) {
        if (!valid()) { session.dead = true; session.observer.disconnect(); return; }
        entries.forEach(function (entry) { if (entry.isIntersecting) { session.observer.unobserve(entry.target); var record = cards.find(function (card) { return card.el === entry.target; }); if (record) session.queue.push(record); } }); drain();
      }, { rootMargin: '80px' });
      function observe(record) { if (!valid()) return; session.images.push(record.img); record.retry.onclick = function () { if (valid() && !record.loading && !record.done) { record.img.removeAttribute('src'); session.queue.push(record); drain(); } }; session.observer.observe(record.el); }
      cards.forEach(observe); return observe;
    }
    function dateRows(rows, stamp) {
      var groups = s.scan && Array.isArray(s.scan.date_groups) ? s.scan.date_groups : null;
      var active = s.groupMode === 'date' && !!groups, drawing = view;
      view.dateTree.hidden = !active; view.browseLayout.classList.toggle('is-date-layout', active); view.dateTree.replaceChildren();
      if (!active) return rows;
      var byKey = new Map(), counts = new Map(), byDay = new Map();
      groups.forEach(function (group) { byKey.set(group.key, group); });
      rows.forEach(function (row) {
        (row.date_keys || []).forEach(function (key) { counts.set(key, (counts.get(key) || 0) + 1); });
        if (!byDay.has(row.date_key)) byDay.set(row.date_key, []); byDay.get(row.date_key).push(row);
      });
      if (!byKey.has(s.dateKey) || !counts.get(s.dateKey)) s.dateKey = '';
      var selected = byKey.get(s.dateKey), parent = selected && selected.depth === 2 ? selected.parent : s.dateKey || '';
      var trail = [], cursor = selected;
      while (cursor && trail.length < 3) { trail.unshift(cursor.label); cursor = byKey.get(cursor.parent); }
      view.dateTree.appendChild(h('div', { class: 'row-title' }, '日期分组'));
      view.dateTree.appendChild(h('div', { class: 'small is-date-trail', role: 'status' }, trail.length ? trail.join(' / ') : '全部日期'));
      function choose(key) { if (locked()) return; s.dateKey = key; s.page = 1; drawItems(); }
      var all = button('全部日期 · ' + rows.length, function () { choose(''); }, 'ghost mini', 'date-all'); all.disabled = locked();
      view.dateTree.appendChild(all);
      if (selected) { var back = button('上一级日期', function () { choose(selected.parent); }, 'ghost mini', 'date-parent'); back.disabled = locked(); view.dateTree.appendChild(back); }
      var list = h('div', { class: 'is-date-options' }); view.dateTree.appendChild(list);
      var children = groups.filter(function (group) { return group.parent === parent && counts.get(group.key); });
      function append(start) {
        if (!current() || drawing !== view || stamp !== view.drawStamp) return;
        children.slice(start, start + 20).forEach(function (group) {
          var option = button(group.label + ' · ' + counts.get(group.key), function () { choose(group.key); }, 'ghost', 'date-group');
          option.dataset.dateKey = group.key; option.setAttribute('aria-current', group.key === s.dateKey ? 'true' : 'false'); option.disabled = locked(); list.appendChild(option);
        });
        if (start + 20 < children.length) requestAnimationFrame(function () { append(start + 20); });
      }
      append(0);
      var ordered = []; groups.forEach(function (group) { if (group.depth === 2 && byDay.has(group.key)) ordered = ordered.concat(byDay.get(group.key)); });
      return ordered.filter(function (row) { return !s.dateKey || (row.date_keys || []).indexOf(s.dateKey) >= 0; });
    }
    function drawItems() {
      if (!current() || !view) return;
      var drawing = view, stamp = ++view.drawStamp;
      clearDrag(); releaseThumbnails();
      var known = new Set(s.items.map(function (r) { return r.ref; })); s.selected.forEach(function (ref) { if (!known.has(ref)) s.selected.delete(ref); });
      view.stats.textContent = s.scan ? '扫描 ' + s.scan.total_files + ' 个 · 当前列表 ' + s.items.length + ' 个' + (s.scan.truncated ? '；超过显示上限，请缩小范围' : '') + '；标识约五分钟有效' : '尚无有效扫描；请扫描源目录或选中分类目录复检。';
      if (!s.items.length) { dateRows([], stamp); s.activeRef = ''; view.ordered = []; view.list.replaceChildren(h('p', { class: 'small' }, s.scan ? '当前筛选没有媒体，可调整筛选后重新扫描。' : '请先扫描媒体，再勾选需要操作的文件。')); sync(); return; }
      var columns = [{ key:'selected',label:'选择' },{ key:'name',label:'文件名' },{ key:'kind',label:'类型' },{ key:'folder',label:'来源' },{ key:'size',label:'大小' },{ key:'mtime',label:'修改时间' },{ key:'actions',label:'操作' }];
      var rows = dateRows(ctx.sortRows(s.items, columns, s), stamp), max = Math.max(1, Math.ceil(rows.length / 200)); s.page = Math.min(s.page, max);
      view.ordered = rows; if (!rows.some(function (row) { return row.ref === s.activeRef; })) s.activeRef = rows.length ? rows[0].ref : '';
      if (s.focusFreshRef && s.focusFreshRef === s.activeRef) s.page = Math.floor(rows.findIndex(function (row) { return row.ref === s.activeRef; }) / 200) + 1;
      var head = h('tr'), tbody = h('tbody'); columns.forEach(function (col) { var th = h('th', { scope:'col' }); if (['selected','actions'].indexOf(col.key) >= 0) th.textContent = col.label; else th.appendChild(button(col.label + (s.order === col.key ? (s.asc ? ' ↑' : ' ↓') : ''), function () { ctx.cycleSort(s,col.key); s.page=1; drawItems(); }, 'ghost mini')); head.appendChild(th); });
      var table = h('table', { class:'db-table is-table' }, h('thead', {}, head), tbody), footer = h('div', { class:'toolbar is-table-footer' });
      var shown = rows.slice((s.page-1)*200,s.page*200), lastTableDate = '', lastThumbnailDate = '';
      function chunk(start) { if (!current() || drawing !== view || stamp !== view.drawStamp) return; shown.slice(start,start+20).forEach(function (row) {
        if (s.groupMode === 'date' && s.scan && Array.isArray(s.scan.date_groups) && lastTableDate !== row.date_key) { lastTableDate = row.date_key; tbody.appendChild(h('tr', { class: 'is-date-divider' }, h('td', { colspan: String(columns.length) }, row.date_label))); }
        var check = h('input', { type:'checkbox', checked:s.selected.has(row.ref), disabled:locked(), 'aria-label':'选择 ' + row.name }); check.onchange=function () { if (check.checked) s.selected.add(row.ref); else s.selected.delete(row.ref); activateMedia(row, false); };
        var action = h('div', { class:'is-row-actions' }, button('预览', function () { preview(row); }, 'mini'), button('信息', function () { metadata(row); }, 'mini'));
        var tr=h('tr'); wireMediaItem(tr,row); [check,row.name,row.is_image?'图片':'视频',row.folder,ctx.fmtBytes(row.size),row.mtime,action].forEach(function (value,i) { tr.appendChild(h('td',{ 'data-label':columns[i].label, title:typeof value==='string'?value:'' },value)); }); tbody.appendChild(tr);
      }); if (start+20<shown.length) requestAnimationFrame(function () { chunk(start+20); }); }
      var prev=button('上一页',function () { s.page--;drawItems(); }), next=button('下一页',function () { s.page++;drawItems(); }); prev.disabled=s.page<=1;next.disabled=s.page>=max;
      footer.append(prev,h('span',{class:'small'},'第 '+s.page+' / '+max+' 页 · 共 '+rows.length+' 个'),next);
      if (s.browseMode === 'thumbnails') {
        var grid = h('div', { class: 'is-thumbnail-grid' }), cards = [];
        view.list.replaceChildren(grid, footer); var observeThumbnail = beginThumbnails(cards);
        function thumbnailChunk(start) { if (!current() || drawing !== view || stamp !== view.drawStamp) return; shown.slice(start, start + 20).forEach(function (row) {
          if (s.groupMode === 'date' && s.scan && Array.isArray(s.scan.date_groups) && lastThumbnailDate !== row.date_key) { lastThumbnailDate = row.date_key; grid.appendChild(h('div', { class: 'is-date-heading' }, row.date_label)); }
          var check = h('input', { type: 'checkbox', checked: s.selected.has(row.ref), disabled: locked(), 'aria-label': '选择 ' + row.name });
          check.onchange = function () { if (check.checked) s.selected.add(row.ref); else s.selected.delete(row.ref); activateMedia(row, false); };
          var img = h('img', { alt: row.name + '的首帧缩略图', decoding: 'async', draggable: false }), status = h('span', { class: 'small' }, '首帧未载入');
          var retry = button('重试首帧', function () {}, 'mini'); retry.hidden = true;
          var card = h('article', { class: 'is-thumbnail-card', role: 'group', 'aria-label': '媒体 ' + row.name },
            h('div', { class: 'is-thumbnail-image' }, img), h('label', { class: 'is-thumbnail-name' }, check, h('span', {}, row.name)),
            h('div', { class: 'small' }, (row.is_image ? '图片' : '视频首帧') + ' · ' + ctx.fmtBytes(row.size)),
            h('div', { class: 'small' }, '修改时间：' + row.mtime), h('div', { class: 'is-row-actions' }, status, retry, button('预览', function () { preview(row); }, 'mini'), button('信息', function () { metadata(row); }, 'mini')));
          wireMediaItem(card, row); grid.appendChild(card); var record = { el: card, img: img, row: row, status: status, retry: retry }; cards.push(record); observeThumbnail(record);
        }); if (start + 20 < shown.length) requestAnimationFrame(function () { thumbnailChunk(start + 20); }); }
        thumbnailChunk(0); sync();
      } else { view.list.replaceChildren(h('div',{class:'table-wrap'},table),footer);ctx.columnTools(table,footer,columns,rows,s.weights);chunk(0);sync(); }
    }
    function drawAnalysis() {
      view.analysis.replaceChildren(); var result=s.analysis;if(!result)return;view.analysis.appendChild(h('p',{},result.summary||'分析已完成'));
      (result.groups||[]).forEach(function(group,i){view.analysis.appendChild(h('p',{class:'small'},'重复组 '+(i+1)+'：'+group.map(names).join('、')));});
    }
    function settingEqual(left, right) {
      if (left === right) return true;
      if (!left || !right || typeof left !== 'object' || typeof right !== 'object' || Array.isArray(left) !== Array.isArray(right)) return false;
      var a = Object.keys(left).sort(), b = Object.keys(right).sort();
      return JSON.stringify(a) === JSON.stringify(b) && a.every(function (key) { return settingEqual(left[key],right[key]); });
    }
    function confirmSettings(patch, title, description) {
      if (playback.hasWork()) return withPlaybackStopped(function () { confirmSettings(patch, title, description); });
      var revision=s.data.revision;dialogBox(title,h('div',{},h('p',{},description),h('p',{},'新设置会使旧扫描和计划失效；保存后重新读取核对。')),'保存',function(){
        if(locked())return;s.saving=true;s.pendingSettings=patch;sync();
        post('/api/image-sorter/settings',{revision:revision,patch:patch,confirmed:true}).then(function(data){if(!data||!data.revision)throw new Error('保存结果未核实');s.saveUnknown=true;s.message='设置已提交，正在重新读取核对…';return api('/api/image-sorter');}).then(function(data){if(!data.settings||Object.keys(patch).some(function(key){return !settingEqual(data.settings[key],patch[key]);}))throw new Error('设置回读不一致');s.data=data;clearSavedDraft(patch);s.saveUnknown=false;s.pendingSettings=null;s.items=[];s.scan=null;s.plan=null;s.selected.clear();s.folder='';s.targets=data.targets||[];s.message='媒体设置已保存并重新读取；请重新扫描。';}).catch(function(){s.saveUnknown=true;s.message='设置保存结果未核实，请重新读取后核对；不会自动重放保存。';}).finally(function(){s.saving=false;refresh();});
      });
    }
    function saveShortcuts() {
      var spec=s.data&&s.data.shortcut_spec;if(locked()||!spec||spec.valid!==true)return;
      var mapping=JSON.parse(JSON.stringify(s.data.settings.shortcuts||{})),seen={};
      try {
        spec.actions.forEach(function(row){
          if(!row.editable)return;var value=s.shortcutDraft[row.id];
          if(value===row.bindings.join(', '))return;
          if(!value.trim()){delete mapping[row.id];return;}
          var keys=value.split(',').map(function(key){return normalizeShortcut(key.trim());});
          if(!keys.length||keys.length>spec.max_bindings)throw new Error(row.label+'最多设置 '+spec.max_bindings+' 个按键');
          mapping[row.id]=keys;
        });
        spec.actions.forEach(function(row){
          (mapping[row.id]||row.defaults).forEach(function(key){
            var normalized=browserKey(key,row.id);
            if(seen[normalized])throw new Error(row.label+'与「'+seen[normalized]+'」按键冲突');
            if(row.editable&&!browserShortcut(key,row.id))throw new Error(row.label+'包含浏览器或系统保留组合');
            seen[normalized]=row.label;
          });
        });
      }catch(error){return tell(error.message);}
      confirmSettings({shortcuts:mapping},'保存自定义快捷键','将保存与桌面共享的快捷键映射。网页固定模式保持现有按键；播放/保留按当前媒体发起播放或保留计划。');
    }
    function clearSavedDraft(patch) {
      if (Object.prototype.hasOwnProperty.call(patch,'shortcuts')) { s.shortcutDraft = null; s.shortcutDraftBase = null; }
      else if (Object.prototype.hasOwnProperty.call(patch,'rename_templates')) { s.libraryDraft = null; s.libraryDraftBase = null; s.libraryRepair = false; }
      else { s.draft = null; s.draftBase = null; }
    }
    function refreshPristineDrafts() {
      if (s.draft && settingEqual(s.draft,s.draftBase)) { s.draft=null; s.draftBase=null; }
      if (s.shortcutDraft && settingEqual(s.shortcutDraft,s.shortcutDraftBase)) { s.shortcutDraft=null; s.shortcutDraftBase=null; }
      if (s.libraryDraft && !s.libraryRepair && settingEqual(s.libraryDraft,s.libraryDraftBase)) { s.libraryDraft=null; s.libraryDraftBase=null; }
    }
    function renameMedia() {
      if (locked() || s.selected.size !== 1 || !s.scan) return;
      var refs=Array.from(s.selected), settings=s.data.settings, spec=s.data.rename_library_spec;
      var valid=!!(spec&&spec.valid===true), templates=valid?Object.keys(settings.rename_templates||{}):[];
      var mode=choices([['manual','手动输入'],['template','已保存模板']],'命名方式','manual');
      var input=h('input',{class:'input','aria-label':'新文件名',value:names(refs[0])});
      var template=choices(templates.map(function(name){return [name,name];}),'使用已保存模板',templates[0]||'');
      if (!templates.length) mode.options[1].disabled=true;
      function selectMode(){input.disabled=mode.value!=='manual';template.disabled=mode.value!=='template';}
      mode.onchange=selectMode;selectMode();
      var selected=[], tagHost=h('div',{class:'toolbar','aria-label':'追加分类词'});
      (valid?settings.rename_tags||[]:[]).forEach(function(tag){
        var tick=h('input',{type:'checkbox','aria-label':'追加分类词：'+tag});
        tick.onchange=function(){if(tick.checked){if(selected.length>=spec.limits.selection){tick.checked=false;tell('每次最多选择 '+spec.limits.selection+' 个分类词。');return;}selected.push(tag);}else selected=selected.filter(function(value){return value!==tag;});};
        tagHost.appendChild(field(tag,tick));
      });
      dialogBox('重命名媒体',h('div',{},field('命名方式',mode),field('新文件名',input),field('已保存模板',template),h('p',{class:'small'},valid?'模板与分类词仅使用已保存内容；未保存的词库草稿不会用于改名。分类词按选中顺序追加。':'现有重命名库无法核实；仍可手动改名，请在词库中明确重置并保存后使用模板。'),tagHost),'预览计划',function(){
        if (locked() || refs[0]!==Array.from(s.selected)[0] || s.selected.size!==1) return;
        var payload={action:'rename',refs:refs};
        if(mode.value==='template')payload.template_name=template.value;
        else {if(!input.value.trim()){tell('名称不能为空，请重新输入。');return;}payload.name=input.value.trim();}
        if(selected.length)payload.tags=selected.slice();
        requestPlan(payload);
      });
    }
    function saveLibrary() {
      if(locked() || !view.libraryEditable)return;
      var draft=s.libraryDraft,limits=s.data.rename_library_spec.limits,seen=new Set(),tags=new Set();
      try {
        if(draft.templates.length>limits.templates||draft.tags.length>limits.tags)throw new Error('模板或分类词数量超出允许范围');
        draft.templates.forEach(function(row){if(!row.name||row.name!==row.name.trim()||row.name.length>limits.name||seen.has(row.name))throw new Error('模板名称不能为空、重复或带首尾空白，最多 '+limits.name+' 字');seen.add(row.name);if(!row.pattern||row.pattern!==row.pattern.trim()||row.pattern.length>limits.pattern)throw new Error('模板内容不能为空或带首尾空白，最多 '+limits.pattern+' 字');});
        draft.tags.forEach(function(tag){if(!tag||tag!==tag.trim()||tag.length>limits.name||tags.has(tag))throw new Error('分类词不能为空、重复或带首尾空白，最多 '+limits.name+' 字');tags.add(tag);});
      } catch(error){return tell(error.message);}
      confirmSettings({rename_templates:Object.fromEntries(draft.templates.map(function(row){return [row.name,row.pattern];})),rename_tags:draft.tags.slice()},'保存重命名词库','将保存模板与分类词，并替换当前已保存词库。只保存词库，不会重命名媒体；其他未保存的设置与快捷键草稿保留。');
    }
    function libraryEditor(data) {
      var spec=data.rename_library_spec, available=!!(spec&&Array.isArray(spec.tokens)&&spec.limits&&spec.defaults);
      var valid=available&&spec.valid===true, editable=available&&(valid||s.libraryRepair===true);
      var controls=[],resets=[],editor=h('details',{'data-is':'rename-library-editor'});
      editor.open=!!s.libraryEditorOpen;editor.ontoggle=function(){s.libraryEditorOpen=editor.open;};
      if(!s.libraryDraft) { s.libraryDraft={templates:Object.entries(valid?data.settings.rename_templates||{}:{}).map(function(row){return {name:row[0],pattern:row[1]};}),tags:(valid?data.settings.rename_tags||[]:[]).slice()}; s.libraryDraftBase=JSON.parse(JSON.stringify(s.libraryDraft)); }

      function placeholderBrowser() {
        // Labels are UI translations; the server list alone defines the tokens and their order.
        var labels = {"source_name":"源文件名（不含扩展名）","format":"文件格式，如 JPG/MP4","resolution":"分辨率，如 1920x1080","file_size":"文件大小，如 2.3MB","created_time":"文件创建时间","modified_time":"文件修改时间","captured_time":"拍摄时间（有 Exif 时）","codec":"编码格式（视频常见）","fps":"帧率（视频）","duration":"时长（视频）","bitrate":"码率（视频）","maker":"设备制造商","camera_model":"相机型号","lens_model":"镜头型号","iso":"ISO 感光度","aperture":"光圈值","exposure_time":"曝光时间","focal_length":"焦距","date":"当前日期（YYYYMMDD）","time":"当前时间（HHMMSS）","datetime":"当前日期时间（YYYYMMDD_HHMMSS）"};
        var panel=h('section',{class:'is-token-browser','data-is':'rename-placeholders','aria-label':'重命名占位符'});
        var search=h('input',{class:'input',type:'search',maxlength:'160','aria-label':'搜索占位符',placeholder:'time / source / 分辨率'});
        search.value=typeof s.renameTokenQuery==='string'?s.renameTokenQuery:'';
        var count=h('div',{class:'small',role:'status','data-is':'token-count'}),list=h('div',{class:'is-token-list','data-is':'token-list'});
        var status=h('div',{class:'small',role:'status','data-is':'token-copy-status'});
        var manual=h('input',{class:'input is-token-manual',type:'text',readonly:true,hidden:true,'aria-label':'手动复制占位符'});
        var pending=false,rows=[];
        function active(){return current()&&panel.isConnected;}
        function copied(text){if(!active())return;manual.hidden=true;status.textContent='已复制占位符 '+text;}
        function fallback(text){if(!active())return;manual.value=text;manual.hidden=false;manual.focus();manual.select();status.textContent='未能自动复制，请手动复制下方已选中的占位符。';}
        function copy(text){
          if(!active()||pending)return;
          pending=true;manual.hidden=true;status.textContent='正在复制占位符…';
          rows.forEach(function(row){row.button.disabled=true;});
          function finish(){if(!active())return;pending=false;rows.forEach(function(row){row.button.disabled=false;});}
          try {
            if(!navigator.clipboard||typeof navigator.clipboard.writeText!=='function'){fallback(text);finish();return;}
            Promise.resolve(navigator.clipboard.writeText(text)).then(function(){copied(text);},function(){fallback(text);}).finally(finish);
          } catch(_error){fallback(text);finish();}
        }
        spec.tokens.forEach(function(token){
          var label=Object.prototype.hasOwnProperty.call(labels,token)?labels[token]:'',text='{'+token+'}';
          var item=button(text,function(){copy(text);},'','placeholder-copy');
          item.setAttribute('aria-label','复制占位符 '+text);item.title=label?label+' · 点击复制':'点击复制';
          var row=h('div',{class:'is-token-item','data-token':token},item,label?h('span',{class:'small'},label):null);
          list.appendChild(row);rows.push({token:token,label:label,element:row,button:item});
        });
        var clear=button('清除搜索',function(){search.value='';s.renameTokenQuery='';filter();search.focus();},'','token-search-clear');
        function filter(){
          var query=search.value.trim().toLowerCase(),matched=0;
          rows.forEach(function(row){var visible=!query||('{'+row.token+'}').toLowerCase().indexOf(query)>=0||row.label.toLowerCase().indexOf(query)>=0;row.element.hidden=!visible;if(visible)matched++;});
          list.hidden=matched===0;clear.disabled=!search.value;
          count.textContent=matched?'显示 '+matched+' / '+rows.length+' 个占位符':'没有匹配的占位符，请更换关键词或清除搜索。';
        }
        search.oninput=function(){s.renameTokenQuery=search.value;filter();};
        panel.addEventListener('keydown',function(event){event.stopPropagation();});
        panel.append(h('div',{class:'row-title'},'可用占位符 · 点击复制'),h('div',{class:'toolbar'},field('搜索占位符',search),clear),count,list,status,manual);
        filter();return panel;
      }
      var draft=s.libraryDraft,templateHost=h('div'),tagHost=h('div');
      draft.templates.forEach(function(row,index){
        var name=h('input',{class:'input',type:'text','aria-label':'模板名称 '+(index+1),maxlength:String(spec.limits.name)}),pattern=h('input',{class:'input',type:'text','aria-label':'模板内容 '+(index+1),maxlength:String(spec.limits.pattern)});name.value=row.name;pattern.value=row.pattern;
        name.oninput=function(){row.name=name.value;};pattern.oninput=function(){row.pattern=pattern.value;};
        var remove=button('删除模板',function(){draft.templates.splice(index,1);refresh();},'danger');controls.push(name,pattern,remove);
        templateHost.appendChild(h('div',{},h('div',{class:'is-fields'},field('模板名称',name),field('模板内容',pattern)),h('div',{class:'toolbar'},remove)));
      });
      draft.tags.forEach(function(value,index){
        var tag=h('input',{class:'input',type:'text','aria-label':'分类词 '+(index+1),maxlength:String(spec.limits.name)});tag.value=value;tag.oninput=function(){draft.tags[index]=tag.value;};
        var remove=button('删除分类词',function(){draft.tags.splice(index,1);refresh();},'danger');controls.push(tag,remove);tagHost.appendChild(h('div',{},field('分类词',tag),h('div',{class:'toolbar'},remove)));
      });
      var addTemplate=button('新增模板',function(){if(draft.templates.length>=spec.limits.templates)return tell('模板数量已达上限。');draft.templates.push({name:'',pattern:'{source_name}'});refresh();},'','library-template-add');
      var addTag=button('新增分类词',function(){if(draft.tags.length>=spec.limits.tags)return tell('分类词数量已达上限。');draft.tags.push('');refresh();},'','library-tag-add');controls.push(addTemplate,addTag);
      var empty=button('重置为空库',function(){s.libraryDraft={templates:[],tags:[]};s.libraryRepair=true;refresh();tell('空库已填入草稿；确认保存后才会替换已保存词库。');},'','library-empty');
      var defaults=button('恢复桌面默认模板',function(){s.libraryDraft={templates:Object.entries(spec.defaults).map(function(row){return {name:row[0],pattern:row[1]};}),tags:valid||s.libraryRepair?draft.tags.slice():[]};s.libraryRepair=true;refresh();tell('桌面默认模板已填入草稿；确认保存后生效。');},'','library-defaults');resets.push(empty,defaults);
      var save=button('保存重命名词库',saveLibrary,'primary','library-save');
      editor.append(h('summary',{},'编辑重命名模板与分类词'),h('p',{class:'small',role:'status'},valid?'与桌面共享已保存词库；增删改先保留为草稿，保存不会改变媒体文件。':available?spec.reason||'现有词库无法核实，请明确重置后保存；其它媒体操作仍可使用。':'词库设置尚未核实，请重新读取。'),available?placeholderBrowser():null,h('div',{class:'toolbar'},empty,defaults),h('div',{class:'row-title'},'重命名模板'),templateHost,h('div',{class:'toolbar'},addTemplate),h('div',{class:'row-title'},'分类词'),tagHost,h('div',{class:'toolbar'},addTag,save));
      controls.forEach(function(el){el.disabled=!editable;});resets.forEach(function(el){el.disabled=!available;});
      return {element:editor,controls:controls,resets:resets,save:save,editable:editable,available:available};
    }
    function saveSettings() {
      if(locked())return; var f=view.form, patch;
      try{patch={source_folders:f.sources.value.split(/\r?\n/).map(function(v){return v.trim();}).filter(Boolean),work_dir:f.work.value.trim(),classified_target_folders:f.classified.value.split(/\r?\n/).map(function(v){return v.trim();}).filter(Boolean),file_operation_mode:f.mode.value,auto_rename_enabled:f.auto.checked,auto_rename_pattern:f.pattern.value,sort_order:f.sort.value,view_mode:f.viewMode.value,random_sample_size:integer(f.sample,'默认抽样数量',1,2000),duplicate_keep:f.keep.value,filter_screened_files:f.filtered.checked};}catch(error){return tell(error.message);}
      confirmSettings(patch,'保存媒体设置','将保存源目录、工作目录、已分类目录与命名扫描选项。仅保存媒体设置，其他配置保持原状。');
    }
    function render(data) {
      if(!current())return;clearDrag();releaseThumbnails();++targetSequence;s.data=data;if(!s.targets)s.targets=data.targets||[];var settings=data.settings||{};
      if(!s.draft){s.draft=JSON.parse(JSON.stringify(settings));s.draftBase=JSON.parse(JSON.stringify(settings));}var draft=s.draft,inputs=[];
      function input(key,label,value,type){var el=h(type==='textarea'?'textarea':'input',{class:type==='textarea'?'textarea':'input',rows:type==='textarea'?'3':null,type:type==='textarea'?null:'text','aria-label':label});el.value=value||'';el.oninput=function(){draft[key]=type==='textarea'?el.value.split(/\r?\n/):el.value;};inputs.push(el);return el;}
      function opt(key,label,values,value){var el=choices(values,label,value);el.onchange=function(){draft[key]=el.value;};inputs.push(el);return el;}
      function tick(key,label,value){var el=h('input',{type:'checkbox',checked:!!value,'aria-label':label});el.onchange=function(){draft[key]=el.checked;};inputs.push(el);return el;}
      var form={sources:input('source_folders','源目录（每行一个）',(draft.source_folders||[]).join('\n'),'textarea'),work:input('work_dir','分类工作目录',draft.work_dir),classified:input('classified_target_folders','已分类目录（每行一个）',(draft.classified_target_folders||[]).join('\n'),'textarea'),mode:opt('file_operation_mode','默认分类方式',[['copy','复制'],['move','移动']],draft.file_operation_mode||'copy'),auto:tick('auto_rename_enabled','自动命名',draft.auto_rename_enabled),pattern:input('auto_rename_pattern','命名模板',draft.auto_rename_pattern||'{source_name}'),sort:opt('sort_order','默认扫描排序',[['path','路径'],['create_time','创建时间'],['random','随机']],draft.sort_order||'path'),viewMode:opt('view_mode','桌面视图',[['default','默认'],['date','日期'],['random','随机']],draft.view_mode||'date'),sample:number(draft.random_sample_size||50,'默认抽样数量',2000,1),keep:opt('duplicate_keep','默认重复保留',[['latest','优先最新'],['manual','手动核对']],draft.duplicate_keep||'latest'),filtered:tick('filter_screened_files','排除已筛选标记',draft.filter_screened_files)};inputs.push(form.sample);form.sample.oninput=function(){draft.random_sample_size=form.sample.value;};
      var kind=choices([['all','全部'],['image','图片'],['video','视频']],'媒体类型',s.kind||'all'),search=h('input',{class:'input grow',value:s.q||'','aria-label':'搜索文件名',placeholder:'搜索文件名'}),sort=choices([['path','路径'],['create_time','创建时间'],['random','随机']],'本次扫描排序',s.sortOrder||settings.sort_order||'path'),sample=number(s.sample||'','本次抽样数量',2000,1),review=h('input',{type:'checkbox',checked:!!s.review,'aria-label':'复检当前分类目录'});sample.value=s.sample||'';
      search.oninput=function(){s.q=search.value;};kind.onchange=function(){s.kind=kind.value;};sort.onchange=function(){s.sortOrder=sort.value;};sample.oninput=function(){s.sample=sample.value;};review.onchange=function(){s.review=review.checked;};
      var target=h('select',{class:'select','aria-label':'目标分类目录'}),folderNote=h('div',{class:'small'}),dropTargets=h('div',{class:'toolbar is-drop-targets','aria-label':'内部拖拽分类目录'});target.onchange=function(){clearDrag();drawTargets();};
      var copy=button('复制',function(){requestPlan({action:'copy',refs:Array.from(s.selected),target:target.value});}),move=button('移动',function(){requestPlan({action:'move',refs:Array.from(s.selected),target:target.value});}),remove=button('移入删除',function(){requestPlan({action:'delete',refs:Array.from(s.selected)});},'danger');
      var rename=button('重命名',renameMedia);
      var outputDraft=s.outputOptions,outputKind=choices([['image','图片'],['video','视频']],'另存媒体类型',outputDraft.kind),format=choices([['jpg','JPG'],['png','PNG'],['webp','WEBP']],'另存格式',outputDraft.format),quality=number(outputDraft.quality,'图片质量',100,1),width=number(outputDraft.max_width,'最大宽度',7680),height=number(outputDraft.max_height,'最大高度',4320),crf=number(outputDraft.video_crf,'视频质量 CRF',35,18);
      outputKind.onchange=function(){outputDraft.kind=outputKind.value;format.replaceChildren();(outputKind.value==='video'?[['mp4','MP4']]:[['jpg','JPG'],['png','PNG'],['webp','WEBP']]).forEach(function(r){format.appendChild(h('option',{value:r[0]},r[1]));});if(Array.from(format.options).some(function(o){return o.value===outputDraft.format;}))format.value=outputDraft.format;outputDraft.format=format.value;};outputKind.onchange();format.onchange=function(){outputDraft.format=format.value;};
      [[quality,'quality'],[width,'max_width'],[height,'max_height'],[crf,'video_crf']].forEach(function(row){row[0].oninput=function(){outputDraft[row[1]]=row[0].value;};});
      var output=button('另存媒体',function(){try{requestPlan({action:'output',refs:Array.from(s.selected),target:target.value,options:{kind:outputKind.value,format:format.value,quality:integer(quality,'图片质量',1,100),max_width:integer(width,'最大宽度',32,7680,true),max_height:integer(height,'最大高度',32,4320,true),video_crf:integer(crf,'视频质量',18,35)}});}catch(error){tell(error.message);}},'primary');
      var open=button('进入分类',function(){var t=selectedTarget();if(t&&t.exists)refreshTargets(t.target);}),up=button('上一级',function(){refreshTargets(s.folder.split('/').slice(0,-1).join('/'));}),home=button('工作目录',function(){refreshTargets('');});
      var create=button('新建分类',function(){inputDialog('新建分类','分类名称','',function(name){requestPlan({action:'folder_create',name:(s.folder?s.folder+'/':'')+name});});});
      var folderRename=button('重命名分类',function(){var t=selectedTarget();if(t&&!t.builtin)inputDialog('重命名分类','新分类名称',t.name,function(name){requestPlan({action:'folder_rename',name:t.target,new_name:name});});});
      var folderArchive=button('归档分类',function(){var t=selectedTarget();if(t&&!t.builtin)requestPlan({action:'folder_archive',name:t.target});},'danger');
      var folderClear=button('永久清空内容',requestFolderClear,'danger','folder-clear');
      var md5=button('排除已分类',function(){analysis('md5');}),duplicates=button('检测重复',function(){analysis('duplicates');}),keep=choices([['latest','优先最新'],['manual','手动核对']],'本次重复保留',settings.duplicate_keep||'latest');
      var compare=button('比较图片',function(){var pair=comparison();if(pair.length!==2)return;window.MediaCompare.open({items:s.items,reference:pair[0],candidate:pair[1],trigger:compare,previewUrl:function(row){return ctx.withToken('/api/image-sorter/preview?ref='+encodeURIComponent(row.ref));}});});
      var save=button('保存媒体设置',saveSettings,'primary','settings-save'),reread=button('重新读取设置',function(){load(true);},'','settings-reread'),confirmPlan=button('查看待确认计划',showPlan,'','plan-open'),selected=h('span',{class:'small'}),stats=h('div',{class:'small'}),list=h('div'),analysisHost=h('div'),activity=h('div',{class:'toolbar is-activity'});
      var browse=choices([['list','列表'],['thumbnails','缩略浏览']],'媒体浏览方式',s.browseMode||'list'),grouping=choices([['flat','全部媒体'],['date','按日期分组']],'媒体分组方式',s.groupMode||'flat'),dateTree=h('nav',{class:'is-date-tree','aria-label':'媒体日期分组'}),browseLayout=h('div',{class:'is-media-layout'},dateTree,list),fixedKeys=h('input',{type:'checkbox',checked:!!s.fixedKeys,'aria-label':'启用固定快捷键',title:'仅媒体浏览区聚焦时：D/S/→/↓ 保留到所选目录，无所选时使用默认目录；F 到工作目录收藏；1–9 分类；0/W/↑/Delete 移入删除；A/← 上一项；小键盘 1–9 进入目录、0 或 Backspace 返回。分类均先确认。'}),currentHost=h('div',{class:'toolbar is-current-media'});
      var shortcutSpec=data.shortcut_spec,shortcutValid=!!(shortcutSpec&&shortcutSpec.version===1&&shortcutSpec.valid===true&&Array.isArray(shortcutSpec.actions)),customKeys=h('input',{type:'checkbox',checked:shortcutValid&&!!s.customKeys,'aria-label':'启用自定义快捷键'}),shortcutModeNote=h('p',{class:'small',role:'status','data-is':'shortcut-mode'});
      if(!shortcutValid)s.customKeys=false;
      function modeNote(){shortcutModeNote.textContent=s.customKeys?'自定义模式：使用已保存映射；默认 D/→ 下一项，S/↓ 保留到所选目录（无所选时使用默认目录），F 收藏；回车/空格对普通视频播放或暂停，对图片发起保留计划。分类与撤销均先预览确认。':s.fixedKeys?'固定模式：D/S/→/↓ 保留到所选目录，无所选时使用默认目录；F 收藏；1–9 分类；0/W/↑/Delete 移入删除；A/← 上一项。':'快捷键未启用；可选择固定模式或自定义模式，仅媒体浏览区聚焦时生效。';}
      browse.onchange=function(){s.browseMode=browse.value;drawItems();};fixedKeys.onchange=function(){s.fixedKeys=fixedKeys.checked;if(s.fixedKeys){s.customKeys=false;customKeys.checked=false;}modeNote();};customKeys.onchange=function(){s.customKeys=shortcutValid&&customKeys.checked;if(s.customKeys){s.fixedKeys=false;fixedKeys.checked=false;}modeNote();};modeNote();list.setAttribute('data-is','media-browser');list.setAttribute('aria-label','媒体浏览区');list.tabIndex=0;
      var shortcutsSave=button('保存自定义快捷键',saveShortcuts,'primary','shortcuts-save'),shortcutsReset=button('恢复默认草稿',function(){if(locked()||!shortcutValid)return;shortcutSpec.actions.forEach(function(row){if(row.editable)s.shortcutDraft[row.id]=row.defaults.join(', ');});refresh();tell('默认映射已填入草稿；保存并重新读取后生效。');},'','shortcuts-reset'),shortcutFields=h('div',{class:'is-fields'}),shortcutEditor=h('details',{'data-is':'shortcut-editor'});
      shortcutEditor.open=!!s.shortcutEditorOpen;shortcutEditor.ontoggle=function(){s.shortcutEditorOpen=shortcutEditor.open;};
      if(!s.shortcutDraft)s.shortcutDraft={};
      if(shortcutValid)shortcutSpec.actions.forEach(function(row){
        if(typeof s.shortcutDraft[row.id]!=='string')s.shortcutDraft[row.id]=row.bindings.join(', ');
        var el=h('input',{class:'input',type:'text',maxlength:'170','aria-label':'快捷键：'+row.label,'data-shortcut-action':row.id});el.value=s.shortcutDraft[row.id];
        if(row.editable){inputs.push(el);el.oninput=function(){s.shortcutDraft[row.id]=el.value;};}else{el.disabled=true;el.readOnly=true;}
        shortcutFields.appendChild(h('div',{},field(row.label,el),row.reason?h('p',{class:'small'},row.reason):null));
      });
      if(!s.shortcutDraftBase)s.shortcutDraftBase=JSON.parse(JSON.stringify(s.shortcutDraft));
      shortcutEditor.append(h('summary',{},'编辑自定义快捷键'),h('p',{class:'small'},shortcutValid?'与桌面共享映射；每项最多 4 个按键，用英文逗号分隔，留空恢复该动作默认值。支持字母、数字、方向与导航键、Shift 组合、Ctrl+Z 和 Num+0–9；播放/保留还支持主回车与小键盘回车。浏览器及系统保留组合不可用。未保存的草稿不会改变操作。':'现有快捷键配置无法核实，自定义模式已停用；固定模式仍可使用，请在桌面核对映射。'),shortcutFields,h('div',{class:'toolbar'},shortcutsReset,shortcutsSave));
      var library=libraryEditor(data);
      grouping.onchange=function(){s.groupMode=grouping.value;s.page=1;drawItems();};
      inputs.push(browse,grouping,fixedKeys);
      inputs.push(kind,search,sort,sample,review,target,outputKind,format,quality,width,height,crf,keep);
      var activityCard=h('section',{class:'card is-activity-card'},activity);
      view={inputs:inputs,form:form,kind:kind,search:search,sort:sort,sample:sample,review:review,target:target,folderNote:folderNote,dropTargets:dropTargets,current:currentHost,copy:copy,move:move,remove:remove,rename:rename,output:output,md5:md5,duplicates:duplicates,keep:keep,compare:compare,open:open,up:up,home:home,create:create,folderRename:folderRename,folderArchive:folderArchive,folderClear:folderClear,save:save,reread:reread,confirmPlan:confirmPlan,selected:selected,stats:stats,list:list,grouping:grouping,dateTree:dateTree,browseLayout:browseLayout,analysis:analysisHost,activity:activity,activityCard:activityCard,drawStamp:0,customKeys:customKeys,shortcutValid:shortcutValid,shortcutsSave:shortcutsSave,shortcutsReset:shortcutsReset,librarySave:library.save,libraryControls:library.controls,libraryResets:library.resets,libraryEditable:library.editable,libraryAvailable:library.available};
      var scanBtn=button('扫描媒体',scan,'primary','scan');inputs.push(scanBtn);
      body.replaceChildren(
        h('section',{class:'card'},h('div',{class:'row-title'},'媒体目录'),h('div',{class:'is-fields'},field('源目录（每行一个）',form.sources),field('分类工作目录',form.work),field('已分类目录（每行一个）',form.classified)),h('p',{class:'small'},'目录须已存在；只保存媒体设置，不导入或导出配置。'),h('div',{class:'is-fields'},field('默认分类方式',form.mode),field('自动命名',form.auto),field('命名模板',form.pattern),field('默认扫描排序',form.sort),field('桌面视图',form.viewMode),field('默认抽样数量',form.sample),field('默认重复保留',form.keep),field('排除已筛选标记',form.filtered)),h('div',{class:'toolbar'},reread,save)),
        h('section',{class:'card'},h('div',{class:'is-fields'},field('媒体类型',kind),field('搜索文件名',search),field('本次扫描排序',sort),field('本次抽样数量',sample),field('复检当前分类目录',review)),h('div',{class:'toolbar'},stats,scanBtn)),
        h('section',{class:'card'},h('div',{class:'row-title'},'分类目录'),folderNote,h('div',{class:'toolbar'},target,home,up,open),h('div',{class:'toolbar'},create,folderRename,folderArchive,folderClear),dropTargets),
        h('section',{class:'card'},h('div',{class:'toolbar'},selected,copy,move,rename,remove),h('div',{class:'toolbar'},md5,keep,duplicates,compare),h('div',{class:'toolbar'},field('浏览方式',browse),field('媒体分组',grouping),field('固定快捷键',fixedKeys),field('自定义快捷键',customKeys)),shortcutModeNote,shortcutEditor,library.element,currentHost,browseLayout,analysisHost),
        h('section',{class:'card'},h('div',{class:'row-title'},'另存媒体'),h('div',{class:'is-fields'},field('媒体类型',outputKind),field('格式',format),field('图片质量',quality),field('最大宽度',width),field('最大高度',height),field('视频质量 CRF',crf)),h('p',{class:'small'},'宽高为 0 时保持原尺寸；图片质量 1–100，视频 CRF 18–35。视频输出 MP4；LIVP 和多帧 GIF 仅预览。'),h('div',{class:'toolbar'},confirmPlan,output)),
        activityCard);
      drawTargets();drawItems();drawAnalysis();drawReceipt();notice.textContent=s.message||'';sync();attachJob();
    }
    function load(reread) {
      if (reread && playback.hasWork()) return withPlaybackStopped(function () { load(reread); });
      var sequence=++readSequence;tell('正在读取媒体设置…');
      api('/api/image-sorter').then(function(data){if(!current()||sequence!==readSequence)return;if(reread){var pending=s.pendingSettings,matched=pending&&data.settings&&Object.keys(pending).every(function(key){return settingEqual(data.settings[key],pending[key]);});refreshPristineDrafts();if(matched)clearSavedDraft(pending);s.saveUnknown=false;s.pendingSettings=null;s.plan=null;s.scan=null;s.items=[];s.selected.clear();s.folder='';s.targets=data.targets||[];s.message=pending?(matched?'已只读核对保存内容；其它未保存草稿保留，请重新扫描。':'已重新读取，保存内容未完全匹配；草稿保留，请核对后再手动决定是否保存。'):'已重新读取已保存设置；未保存草稿保留，请核对后重新扫描。';}render(data);notice.textContent=s.message==='正在读取媒体设置…'?'':s.message;}).catch(function(error){if(!current()||sequence!==readSequence)return;notice.replaceChildren(h('span',{},plainError('媒体设置读取失败',error)),button('重试读取',function(){load(reread);}));});
    }
    s.refresh=function(){if(!current())return;if(s.data)render(s.data);else load();};
    page.addEventListener('keydown',mediaKey);
    var lifetime=new MutationObserver(function(){if(!page.isConnected){if(s.activity&&s.activity.kind==='execute')s.activity.noAuto=true;clearDrag();releaseThumbnails();playback.leave(playbackBinding);lifetime.disconnect();}});lifetime.observe(root,{childList:true});
    if(s.data)render(s.data);else load();
    playbackChanged();
  };
}());
