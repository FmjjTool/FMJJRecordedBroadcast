(function () {
  'use strict';

  var MAX_PREVIEW_BYTES = 20 * 1024 * 1024;
  var activeComparison = null;

  function canPreview(item) {
    return !!item && !!item.is_image && typeof item.ref === 'string'
      && /\.(jpe?g|png|webp|bmp)$/i.test(item.name || '')
      && Number.isFinite(item.size) && item.size >= 0
      && item.size <= MAX_PREVIEW_BYTES;
  }

  function element(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function button(text, title, action) {
    var node = element('button', 'btn', text);
    node.type = 'button';
    node.title = title;
    node.addEventListener('click', action);
    return node;
  }

  function installStyle() {
    if (document.getElementById('media-compare-style')) return;
    var style = element('style');
    style.id = 'media-compare-style';
    style.textContent = [
      '.media-compare{width:calc(100vw - 32px);max-width:1400px;height:calc(100dvh - 32px);max-height:100dvh;margin:auto;padding:16px;border:1px solid var(--border);border-radius:12px;background:var(--bg);color:var(--text);overflow:hidden}',
      '.media-compare[open]{display:flex;flex-direction:column;gap:12px}',
      '.media-compare::backdrop{background:var(--bg);opacity:.85}',
      '.media-compare__heading,.media-compare__controls,.media-compare__navigation{display:flex;align-items:center;gap:8px;flex-wrap:wrap;flex:none;min-width:0}',
      '.media-compare__heading strong{font-size:18px;font-weight:600;flex:1}',
      '.media-compare__controls label{display:flex;align-items:center;gap:6px;margin-right:4px}',
      '.media-compare__position{color:var(--muted);font-size:12px}',
      '.media-compare__panes{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;min-height:0;flex:1}',
      '.media-compare__pane{display:flex;flex-direction:column;min-width:0;min-height:0;border:1px solid var(--border);border-radius:10px;overflow:hidden;background:var(--panel)}',
      '.media-compare__caption{display:flex;align-items:center;gap:8px;padding:10px 12px;min-width:0;flex:none}',
      '.media-compare__role{font-size:12px;color:var(--link);flex:none}',
      '.media-compare__name{overflow:hidden;white-space:nowrap;text-overflow:ellipsis;min-width:0;flex:1}',
      '.media-compare__viewport{position:relative;flex:1;min-height:0;overflow:hidden;background:var(--panel-2);touch-action:none;cursor:grab}',
      '.media-compare__viewport:focus-visible{outline:1px solid var(--accent);outline-offset:-1px}',
      '.media-compare__viewport.is-dragging{cursor:grabbing}',
      '.media-compare__image{position:absolute;top:0;left:0;max-width:none;max-height:none;transform-origin:0 0;user-select:none;pointer-events:none}',
      '.media-compare__status{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:16px;text-align:center;color:var(--muted)}',
      '.media-compare__status.is-error{color:var(--danger)}',
      '.media-compare__meta{color:var(--muted);font-size:12px;padding:8px 12px;min-height:32px;flex:none}',
      '.media-compare__hint{color:var(--muted);font-size:12px;flex:none}',
      '@media(max-width:720px){.media-compare{width:calc(100vw - 16px);height:calc(100dvh - 16px);padding:8px}.media-compare[open]{gap:8px}.media-compare__panes{grid-template-columns:minmax(0,1fr);grid-template-rows:repeat(2,minmax(0,1fr));gap:8px}.media-compare__caption{padding:8px}.media-compare__meta{padding:6px 8px;min-height:28px}.media-compare__hint{display:none}}'
    ].join('\n');
    document.head.appendChild(style);
  }

  function open(options) {
    options = options || {};
    var seen = new Set();
    var items = (options.items || []).filter(function (item) {
      if (!canPreview(item) || seen.has(item.ref)) return false;
      seen.add(item.ref);
      return true;
    }).map(function (item) { return Object.assign({}, item); });
    var reference = items.find(function (item) {
      return item.ref === (options.reference && options.reference.ref);
    });
    var candidate = items.find(function (item) {
      return item.ref === (options.candidate && options.candidate.ref);
    });
    if (!reference || !candidate || reference.ref === candidate.ref
        || typeof options.previewUrl !== 'function') return null;
    if (activeComparison) activeComparison.close();
    installStyle();

    var closed = false;
    var dialog = element('dialog', 'media-compare');
    dialog.setAttribute('aria-label', '比较图片');
    var heading = element('div', 'media-compare__heading');
    heading.appendChild(element('strong', '', '比较图片'));
    var closeButton = button('关闭', '关闭比较（Esc）', close);
    heading.appendChild(closeButton);
    dialog.appendChild(heading);

    var controls = element('div', 'media-compare__controls');
    var syncLabel = element('label');
    var syncCheck = element('input');
    syncCheck.type = 'checkbox';
    syncCheck.checked = true;
    syncLabel.appendChild(syncCheck);
    syncLabel.appendChild(document.createTextNode('同步缩放与拖动'));
    controls.appendChild(syncLabel);
    var fitButton = button('适应窗口', '完整显示两张图片；同步开启时使用相同倍率（0）', fitAll);
    var actualButton = button('100%', '按原始像素显示两张图片（1）', actualAll);
    controls.appendChild(fitButton);
    controls.appendChild(actualButton);
    dialog.appendChild(controls);

    var navigation = element('div', 'media-compare__navigation');
    var previousButton = button('上一张', '切换候选图（左方向键）', function () { navigate(-1); });
    var nextButton = button('下一张', '切换候选图（右方向键）', function () { navigate(1); });
    var pinButton = button('设为参考', '将右侧图片设为参考，原参考图移至右侧', swapReference);
    var position = element('span', 'media-compare__position');
    navigation.appendChild(previousButton);
    navigation.appendChild(nextButton);
    navigation.appendChild(pinButton);
    navigation.appendChild(position);
    dialog.appendChild(navigation);

    var panes = element('div', 'media-compare__panes');
    dialog.appendChild(panes);
    var left = createPane('参考图');
    var right = createPane('候选图');
    var activePane = right;
    dialog.appendChild(element('div', 'media-compare__hint',
      '在图片区域滚轮缩放、拖动平移；方向键切换候选图，Esc 关闭。比较不更改文件。'));

    function createPane(role) {
      var pane = { item: null, image: null, ready: false, width: 0, height: 0,
        scale: 1, x: 0.5, y: 0.5, mode: 'fit', drag: null, pendingView: null };
      var box = element('section', 'media-compare__pane');
      box.setAttribute('aria-label', role);
      var caption = element('div', 'media-compare__caption');
      caption.appendChild(element('span', 'media-compare__role', role));
      pane.name = element('span', 'media-compare__name');
      caption.appendChild(pane.name);
      box.appendChild(caption);
      pane.viewport = element('div', 'media-compare__viewport');
      pane.viewport.tabIndex = 0;
      pane.viewport.setAttribute('aria-label', role + '，滚轮缩放，拖动平移');
      pane.status = element('div', 'media-compare__status');
      pane.status.setAttribute('role', 'status');
      pane.viewport.appendChild(pane.status);
      box.appendChild(pane.viewport);
      pane.meta = element('div', 'media-compare__meta');
      box.appendChild(pane.meta);
      panes.appendChild(box);

      pane.viewport.addEventListener('wheel', function (event) {
        event.preventDefault();
        if (!pane.ready) return;
        activePane = pane;
        var unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2
          ? pane.viewport.clientHeight : 1;
        var scale = Math.max(0.0025, Math.min(20,
          pane.scale * Math.exp(-event.deltaY * unit * 0.0015)));
        var rect = pane.viewport.getBoundingClientRect();
        var dx = event.clientX - rect.left - pane.viewport.clientWidth / 2;
        var dy = event.clientY - rect.top - pane.viewport.clientHeight / 2;
        pane.x = clamp(pane.x + dx / pane.width * (1 / pane.scale - 1 / scale));
        pane.y = clamp(pane.y + dy / pane.height * (1 / pane.scale - 1 / scale));
        pane.scale = scale;
        pane.mode = 'manual';
        render(pane);
        synchronize(pane);
      }, { passive: false });
      pane.viewport.addEventListener('pointerdown', function (event) {
        if (!pane.ready || !event.isPrimary || event.button !== 0) return;
        activePane = pane;
        pane.viewport.focus({ preventScroll: true });
        pane.drag = { id: event.pointerId, x: event.clientX, y: event.clientY,
          centerX: pane.x, centerY: pane.y };
        pane.viewport.setPointerCapture(event.pointerId);
        pane.viewport.classList.add('is-dragging');
      });
      pane.viewport.addEventListener('pointermove', function (event) {
        if (!pane.drag || pane.drag.id !== event.pointerId) return;
        pane.x = clamp(pane.drag.centerX
          - (event.clientX - pane.drag.x) / (pane.width * pane.scale));
        pane.y = clamp(pane.drag.centerY
          - (event.clientY - pane.drag.y) / (pane.height * pane.scale));
        pane.mode = 'manual';
        render(pane);
        synchronize(pane);
      });
      function endDrag() {
        pane.drag = null;
        pane.viewport.classList.remove('is-dragging');
      }
      pane.viewport.addEventListener('pointerup', endDrag);
      pane.viewport.addEventListener('pointercancel', endDrag);
      pane.viewport.addEventListener('lostpointercapture', endDrag);
      return pane;
    }

    function clamp(value) { return Math.max(0, Math.min(1, value)); }

    function viewOf(pane) {
      return { scale: pane.scale, x: pane.x, y: pane.y, mode: pane.mode };
    }

    function useView(pane, view) {
      pane.scale = view.scale;
      pane.x = view.x;
      pane.y = view.y;
      pane.mode = 'manual';
      render(pane);
    }

    function synchronize(source) {
      if (!syncCheck.checked || !source.ready) return;
      var target = source === left ? right : left;
      if (target.ready) useView(target, viewOf(source));
      else target.pendingView = viewOf(source);
    }

    function fitScale(pane) {
      return Math.min(Math.max(1, pane.viewport.clientWidth - 16) / pane.width,
        Math.max(1, pane.viewport.clientHeight - 16) / pane.height);
    }

    function fit(pane, scale) {
      if (!pane.ready) return;
      pane.scale = scale === undefined ? fitScale(pane) : scale;
      pane.x = pane.y = 0.5;
      pane.mode = 'fit';
      render(pane);
    }

    function fitAll() {
      [left, right].forEach(function (pane) {
        pane.pendingView = null;
        pane.mode = 'fit';
      });
      refitViews();
    }

    function refitViews() {
      if (syncCheck.checked && left.ready && right.ready
          && left.mode === 'fit' && right.mode === 'fit') {
        var scale = Math.min(fitScale(left), fitScale(right));
        fit(left, scale);
        fit(right, scale);
        return;
      }
      [left, right].forEach(function (pane) {
        if (pane.mode === 'fit') fit(pane);
        else render(pane);
      });
    }

    function actualAll() {
      [left, right].forEach(function (pane) {
        var view = { scale: 1, x: 0.5, y: 0.5, mode: 'manual' };
        if (pane.ready) useView(pane, view);
        else pane.pendingView = view;
      });
    }

    function render(pane) {
      if (!pane.ready || !pane.image) return;
      var x = pane.viewport.clientWidth / 2 - pane.x * pane.width * pane.scale;
      var y = pane.viewport.clientHeight / 2 - pane.y * pane.height * pane.scale;
      pane.image.style.transform = 'translate(' + x + 'px,' + y + 'px) scale(' + pane.scale + ')';
      pane.meta.textContent = pane.width + ' × ' + pane.height + ' · '
        + Math.round(pane.scale * 1000) / 10 + '%';
    }

    function loadPane(pane, item, view) {
      pane.item = item;
      pane.ready = false;
      pane.pendingView = view || null;
      pane.mode = 'fit';
      pane.drag = null;
      pane.viewport.classList.remove('is-dragging');
      if (pane.image) pane.image.remove();
      pane.name.textContent = item.name;
      pane.name.title = (item.folder ? item.folder + '/' : '') + item.name;
      pane.meta.textContent = '正在读取图片…';
      pane.status.className = 'media-compare__status';
      pane.status.replaceChildren(document.createTextNode('正在加载图片…'));
      var image = element('img', 'media-compare__image');
      image.alt = item.name;
      image.draggable = false;
      image.decoding = 'async';
      pane.image = image;
      pane.viewport.appendChild(image);
      image.addEventListener('load', function () {
        if (closed || pane.image !== image) return;
        pane.width = image.naturalWidth;
        pane.height = image.naturalHeight;
        pane.ready = true;
        image.style.width = pane.width + 'px';
        image.style.height = pane.height + 'px';
        pane.status.classList.add('hidden');
        if (pane.pendingView) useView(pane, pane.pendingView);
        refitViews();
        pane.pendingView = null;
        updateNavigation();
      });
      image.addEventListener('error', function () {
        if (closed || pane.image !== image) return;
        image.remove();
        pane.image = null;
        pane.ready = false;
        pane.meta.textContent = '图片加载失败';
        pane.status.classList.add('is-error');
        pane.status.replaceChildren(
          element('span', '', '无法读取图片。请重试；若仍失败，请刷新列表或到桌面端查看。'),
          button('重试加载', '重新读取这张图片', function () {
            var peer = pane === left ? right : left;
            var view = syncCheck.checked && peer.ready && peer.mode !== 'fit'
              ? viewOf(peer) : null;
            loadPane(pane, pane.item, view);
          }));
        updateNavigation();
      });
      var url = options.previewUrl(item);
      image.src = url + (url.indexOf('?') >= 0 ? '&' : '?') + '_compare=' + Date.now();
      updateNavigation();
    }

    function candidates() {
      return items.filter(function (item) { return item.ref !== left.item.ref; });
    }

    function updateNavigation() {
      if (!left.item || !right.item) return;
      var list = candidates();
      var index = list.findIndex(function (item) { return item.ref === right.item.ref; });
      previousButton.disabled = index <= 0;
      nextButton.disabled = index < 0 || index >= list.length - 1;
      pinButton.disabled = !right.ready;
      fitButton.disabled = actualButton.disabled = !left.ready && !right.ready;
      position.textContent = '候选 ' + (index + 1) + ' / ' + list.length;
    }

    function navigate(direction) {
      var list = candidates();
      var index = list.findIndex(function (item) { return item.ref === right.item.ref; });
      var next = list[index + direction];
      if (!next) return;
      var view = syncCheck.checked && left.ready ? viewOf(left) : null;
      loadPane(right, next, view && view.mode !== 'fit' ? view : null);
    }

    function swapReference() {
      if (!right.ready) return;
      var oldReference = left.item;
      var newReference = right.item;
      var referenceView = left.ready && left.mode !== 'fit' ? viewOf(left) : null;
      var candidateView = right.mode !== 'fit' ? viewOf(right) : null;
      if (syncCheck.checked) referenceView = candidateView;
      loadPane(left, newReference, candidateView);
      loadPane(right, oldReference, referenceView);
    }

    function close() {
      if (closed) return;
      closed = true;
      resizeObserver.disconnect();
      ownerObserver.disconnect();
      window.removeEventListener('hashchange', close);
      if (dialog.open) dialog.close();
      dialog.remove();
      [left, right].forEach(function (pane) {
        if (pane.image) pane.image.removeAttribute('src');
      });
      if (activeComparison && activeComparison.close === close) activeComparison = null;
      if (options.trigger && options.trigger.isConnected) options.trigger.focus({ preventScroll: true });
    }

    syncCheck.addEventListener('change', function () {
      if (!syncCheck.checked) return;
      var source = activePane.ready ? activePane : left.ready ? left : right;
      if (source.mode === 'fit') fitAll();
      else synchronize(source);
    });
    dialog.addEventListener('cancel', function (event) { event.preventDefault(); close(); });
    dialog.addEventListener('close', close);
    dialog.addEventListener('keydown', function (event) {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
        event.preventDefault();
        navigate(event.key === 'ArrowLeft' ? -1 : 1);
      } else if (event.key === '0' || event.key === '1') {
        event.preventDefault();
        if (event.key === '0') fitAll();
        else actualAll();
      }
    });
    var resizeObserver = new ResizeObserver(refitViews);
    resizeObserver.observe(left.viewport);
    resizeObserver.observe(right.viewport);
    var ownerObserver = new MutationObserver(function () {
      if (options.trigger && !options.trigger.isConnected) close();
    });
    ownerObserver.observe(document.body, { childList: true, subtree: true });
    window.addEventListener('hashchange', close);
    document.body.appendChild(dialog);
    dialog.showModal();
    activeComparison = { close: close };
    loadPane(left, reference);
    loadPane(right, candidate);
    closeButton.focus({ preventScroll: true });
    return activeComparison;
  }

  window.MediaCompare = { canPreview: canPreview, open: open };
})();
