(function () {
  'use strict';

  var params = new URLSearchParams(location.search);
  var urlToken = params.get('token') || '';
  var token = localStorage.getItem('webui-ticket') || '';
  var gate = document.getElementById('gate');
  var gateToken = document.getElementById('gateToken');
  var gateError = document.getElementById('gateError');
  var content = document.getElementById('content');
  var pageTitle = document.getElementById('pageTitle');
  var toastBox = document.getElementById('toast');
  var sidebar = document.getElementById('sidebar');
  var scrim = document.getElementById('scrim');
  var state = {
    homeDetails: { source: 'all', page: 1, pageSize: 20 },
    route: 'home',
    theme: localStorage.getItem('webui-theme') || 'auto',
    collected: { q: '', pageSize: 100, formats: new Set(), overview: null, cols: {} },
    assets: { tab: 'entries', page: 1, q: '', platform: '', dbPlatform: '', dbPage: 1, dbQ: '', dbOrder: '', dbAsc: false, cat: '', localPage: 1,
      offline: { year: '', selected: null, order: '', asc: true, platforms: new Set(['bilibili', 'douyin_archive']) } },
    record: { platform: '', order: '', asc: true, selected: new Set() },
    trackers: { platform: '', open: '' },
    fangroups: { open: '', tables: {} },
    douyin: { name: '', tab: 'core' },
    chaohua: { topic: '' },
    image_sorter: { kind: 'all', q: '' },
    rename_batch: {
      path: '', recursive: false, filter: 'all', tab: 'rename',
      dirRename: false
    },
    shopping: { tab: 'taobao' },
    tickets: { text: '', scope: 'all', order: '', asc: true, page: 1, selected: new Set(), activity: null, snapshot: null, lastJob: null },
    info_accounts: { platform: '', scope: 'all' },
    artifacts: { tab: 'comments' },
    netdisk: { tab: 'backup' },
    localwiki: { draft: null, checkRequired: false },
    day_counter: { search: '', filter: 'all' },
    audio: { order: '', asc: true, selected: new Set() },
    summaryHandoff: null,
    organize: { order: '', asc: true, selected: new Set() },
    rename: { order: '', asc: true },
    video: { tab: 'convert', order: '', asc: true, selected: new Set() },
    calendar: { day: '', order: '', asc: true, level: 'year', year: null, month: null, date: '', listOpen: false },
    migrate: { order: '', asc: true, selected: new Set(), mode: 'copy', preflightHandle: '',
      activity: null, lastConflictJob: null, lastMigrationJob: null },
    subtitle: { order: '', asc: true, selected: new Set(), formats: new Set() },
    tasks: { order: '', asc: true, testing: null },
    tcdoc: { docKey: '', tab: 'sync', rowsTab: '', rowsPage: 1, rowsNewest: true,
      rowsSort: { order: '', asc: true }, writeTab: 'official', writeDays: 30, writeKey: '',
      bridge: { docKey: '', tabId: '', days: 30, accounts: 'default', dupMode: 'skip' } }
  };
  var routes = {
    home: { title: '工作台', load: renderHome },
    info_accounts: { title: '采集任务', load: renderInfoAccounts },
    info_tools: { title: '采集工具', load: renderInfoTools },
    collected: { title: '采集结果', load: renderCollected },
    assets: { title: '资产库', load: renderAssets },
    netdisk: { title: '网络库', load: renderNetdisk },
    localwiki: { title: '资料站', load: renderLocalWiki },
    livestream_summary: { title: '直播总结', load: renderLivestreamSummary },
    image_sorter: { title: '媒体筛选', load: renderImageSorter },
    rename_batch: { title: '批量改名', load: renderRenameBatch },
    organize: { title: '自动整理', load: renderOrganize },
    editor: { title: '视频操作', load: renderVideo },
    rename: { title: '命名投稿', load: renderRename },
    audio: { title: '音频提取', load: renderAudio },
    subtitle: { title: '字幕转换', load: renderSubtitle },
    calendar: { title: '日历浏览', load: renderCalendar },
    day_counter: { title: '倒数日', load: renderDayCounter },
    migrate: { title: '文件迁移', load: renderMigrate },
    launcher: { title: '快捷跳转', load: renderLauncher },

    record: { title: '直播录制', load: renderRecord },
    music_tracker: { title: '音乐账号', load: renderMusicTracker },
    media_tracker: { title: '网媒账号', load: renderMediaTracker },
    douyin_index: { title: '抖音指数', load: renderDouyinIndex },
    weibo_chaohua: { title: '微博超话', load: renderWeiboChaohua },
    tcdoc: { title: '腾讯文档', load: renderTcdoc },
    fan_groups: { title: '粉丝群', load: renderFanGroups },
    tickets: { title: '票务解析', load: renderTickets },
    shopping: { title: '购物解析', load: renderShoppingHub },
    music_playlist: { title: '歌单制作', load: renderMusicPlaylist },
    music_download: { title: '歌曲下载', load: renderMusicDownload },
    music_ranking: { title: '歌曲榜单', load: renderMusicRanking },
    music_tag: { title: '音乐标签', load: renderMusicTag },
    performance: { title: '性能诊断', load: renderPerformance },
    image_crop: { title: '图片操作', load: function (host) {
      renderDesktopOnly(host, '请在桌面端使用',
        '打开「本地工具 → 图片操作」，即可裁切图片、优化扫描件，或选择「长图拼接」合并多张图片。');
    } },
    cover_maker: { title: '封面制作', load: function (host) {
      window.renderCoverAutomation(host, {
        api: api, post: post, watchJob: watchJob, toast: toast,
        cycleSort: cycleSort, sortRows: sortRows
      });
    } },
    certificate_maker: { title: '证书制作', load: renderCertificates },
    quiz: { title: '刷题工具', load: function (host) {
      renderDesktopOnly(host, '刷题工具',
        '请在桌面端的「本地工具 → 刷题工具」导入题库、练习或查看错题。网页版暂不支持读写本机练习记录。');
    } },
    proxy: { title: '网络代理', load: function (host) {
      renderDesktopOnly(host, '网络代理',
        '网络代理请在桌面端或系统代理中设置。');
    } },
    tasks: { title: '定时任务', load: renderTasks },
    system: { title: '全局设置', load: renderSystem }
  };
  var searchTimer = null;
  var summaryRenderGeneration = 0;
  var tcdocRenderGeneration = 0;
  var musicTagRenderGeneration = 0;
  var launcherRenderGeneration = 0;
  var calendarRenderGeneration = 0;
  var dayCounterRenderGeneration = 0;
  var musicTagDrafts = Object.create(null);
  var musicTagDraftRevision = 0;
  function musicTagDraftNotify() {
    var host = document.querySelector('[data-music-tag-drafts]');
    if (host) host.dispatchEvent(new Event('music-tag-drafts-changed'));
  }
  var playlistRenderGeneration = 0;
  window.addEventListener('beforeunload', function (event) {
    if (!Object.keys(musicTagDrafts).length && !state.localwiki.draft) return;
    event.preventDefault();
    event.returnValue = '';
  });

  function login(master, onDone, onFail) {
    fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-WebUI-Token': master },
      body: '{}', cache: 'no-store'
    }).then(function (response) {
      return response.json().then(function (data) {
        if (response.status === 403) {
          onFail('访问令牌无效，请核对后重试。');
          return;
        }
        if (!response.ok || !data || !data.ticket) {
          onFail('登录失败（' + response.status + '）。');
          return;
        }
        token = data.ticket;
        localStorage.setItem('webui-ticket', token);
        onDone();
      });
    }).catch(function () {
      onFail('无法连接服务，请确认 WebUI 正在运行。');
    });
  }

  function h(tag, props) {
    var node = document.createElement(tag);
    props = props || {};
    Object.keys(props).forEach(function (key) {
      var value = props[key];
      if (value === null || value === undefined || value === false) return;
      if (key === 'class') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key === 'value') node.value = value;
      else if (key === 'checked') node.checked = !!value;
      else if (key === 'selected') node.selected = !!value;
      else if (key === 'dataset') Object.assign(node.dataset, value);
      else if (key.indexOf('on') === 0 && typeof value === 'function') {
        node.addEventListener(key.slice(2).toLowerCase(), value);
      } else {
        node.setAttribute(key, value === true ? '' : value);
      }
    });
    for (var i = 2; i < arguments.length; i++) appendChild(node, arguments[i]);
    return node;
  }

  function appendChild(node, child) {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) {
      child.forEach(function (item) { appendChild(node, item); });
      return;
    }
    node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }

  function setLoading(host, text) {
    host.replaceChildren(h('div', { class: 'loading', text: text || '加载中…' }));
  }

  function setError(host, error, retry) {
    host.replaceChildren(h('div', { class: 'error' },
      '加载失败：' + (error && error.message ? error.message : '未知错误'),
      h('div', { class: 'small', style: 'margin-top:8px;color:var(--muted)' }, '请确认服务端仍在运行并重试。'),
      retry ? h('button', { class: 'btn', type: 'button', style: 'margin-top:10px', onclick: retry }, '重试') : null));
  }

  function toast(text, type) {
    toastBox.textContent = text;
    toastBox.className = 'toast' + (type ? ' ' + type : '');
    clearTimeout(toastBox._timer);
    toastBox._timer = setTimeout(function () {
      toastBox.className = 'toast hidden';
    }, 3200);
  }

  function showGate(message) {
    gate.classList.remove('hidden');
    gateError.textContent = message || '';
    setTimeout(function () { gateToken.focus(); }, 30);
  }

  function api(path, options) {
    options = options || {};
    var headers = Object.assign({}, options.headers || {});
    if (token) headers['X-WebUI-Token'] = token;
    return fetch(path, Object.assign({}, options, { headers: headers, cache: 'no-store' }))
      .then(function (response) {
        return response.text().then(function (text) {
          var data = null;
          try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
          if (response.status === 403) {
            clearStaleSession();
            throw new Error('需要访问令牌');
          }
          if (!response.ok) {
            var message = data && data.error ? data.error : ('请求失败（' + response.status + '）');
            throw new Error(message);
          }
          return data;
        });
      });
  }

  function post(path, body) {
    return api(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    });
  }

  function withToken(path) {
    return path + (path.indexOf('?') >= 0 ? '&' : '?') + 'token=' + encodeURIComponent(token);
  }

  function readMusicPlaybackBlob(playbackId, signal) {
    if (!/^mp_[A-Za-z0-9_-]{32}$/.test(playbackId)) return Promise.reject(new Error('播放参数无效'));
    var headers = token ? { 'X-WebUI-Token': token } : {};
    return fetch('/api/music-playback/content?playback_id=' + encodeURIComponent(playbackId),
      { headers: headers, cache: 'no-store', signal: signal }).then(function (response) {
        if (response.status === 403) clearStaleSession();
        var size = Number(response.headers.get('Content-Length') || 0);
        var mime = response.headers.get('Content-Type') || '';
        if (!response.ok || !new RegExp('^audio/[a-z0-9.+-]+$', 'i').test(mime) || size > 64 * 1024 * 1024) {
          throw new Error('音频载入失败');
        }
        return response.blob();
      }).then(function (blob) {
        if (!blob.size || blob.size > 64 * 1024 * 1024) throw new Error('音频载入失败');
        return blob;
      });
  }

  function downloadPost(path, body, fallbackName) {
    var headers = { 'Content-Type': 'application/json' };
    if (token) headers['X-WebUI-Token'] = token;
    return fetch(path, {
      method: 'POST', headers: headers, body: JSON.stringify(body || {})
    }).then(function (response) {
      if (!response.ok) {
        return response.text().then(function (text) {
          var data = null;
          try { data = text ? JSON.parse(text) : null; } catch (e) { data = null; }
          throw new Error(data && data.error ? data.error : ('导出失败（' + response.status + '）'));
        });
      }
      return response.blob().then(function (blob) {
        var url = URL.createObjectURL(blob);
        var link = document.createElement('a');
        link.href = url;
        link.download = fallbackName || 'download';
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
      });
    });
  }

  function pager(host, page, pages, total, onChange) {
    host.replaceChildren(
      h('span', { class: 'page-text' }, '第 ' + page + ' / ' + pages + ' 页 · 共 ' + total + ' 条'),
      h('button', { class: 'btn', type: 'button', disabled: page <= 1, onclick: function () { onChange(1); } }, '首页'),
      h('button', { class: 'btn', type: 'button', disabled: page <= 1, onclick: function () { onChange(page - 1); } }, '上一页'),
      h('button', { class: 'btn', type: 'button', disabled: page >= pages, onclick: function () { onChange(page + 1); } }, '下一页'),
      h('button', { class: 'btn', type: 'button', disabled: page >= pages, onclick: function () { onChange(pages); } }, '末页'));
  }

  function empty(text) {
    return h('div', { class: 'empty' }, text);
  }

  function statCard(label, value, note) {
    return h('div', { class: 'stat' },
      h('div', { class: 'label' }, label),
      h('div', { class: 'value' }, value == null ? '-' : String(value)),
      note ? h('div', { class: 'note' }, note) : null);
  }

  function fmtTime(value) {
    return value ? String(value).replace('T', ' ') : '-';
  }

  function fmtNumber(value) {
    var number = Number(value || 0);
    return Number.isFinite(number) ? number.toLocaleString('zh-CN') : '0';
  }

  function selectedCountText(count) {
    return count ? ('已选 ' + count + ' 条') : '未选择条目';
  }

  function applyTheme() {
    document.documentElement.dataset.theme = state.theme;
    var btn = document.getElementById('themeBtn');
    var effectiveDark = state.theme === 'dark' ||
      (state.theme === 'auto' && window.matchMedia &&
        window.matchMedia('(prefers-color-scheme: dark)').matches);
    btn.textContent = effectiveDark ? '浅色' : '深色';
  }

  function toggleTheme() {
    var effectiveDark = state.theme === 'dark' ||
      (state.theme === 'auto' && window.matchMedia &&
        window.matchMedia('(prefers-color-scheme: dark)').matches);
    state.theme = effectiveDark ? 'light' : 'dark';
    localStorage.setItem('webui-theme', state.theme);
    applyTheme();
  }

  function navigate(route) {
    if (!routes[route]) route = 'home';
    if (state.route === 'image_sorter' && state.image_sorter && state.image_sorter.playbackController) {
      state.image_sorter.playbackController.leave();
    }
    if (state.route === 'livestream_summary' && route !== 'livestream_summary') {
      state.summaryHandoff = null;
    }
    state.route = route;
    location.hash = '#/' + route;
    document.querySelectorAll('.nav-item').forEach(function (button) {
      button.classList.toggle('active', button.dataset.route === route);
    });
    pageTitle.textContent = routes[route].title;
    sidebar.classList.remove('open');
    scrim.classList.remove('show');
    content.replaceChildren();
    try {
      routes[route].load(content);
    } catch (error) {
      setError(content, error, function () { navigate(route); });
      if (window.console && console.error) {
        console.error('页面渲染失败', route, error);
      }
    }
  }

  function watchJob(host, jobId, onDone, options) {
    options = options || {};
    host.replaceChildren();
    var box = h('div', { class: 'job' });
    var head = h('div', { class: 'job-head' });
    var status = h('span', { class: 'job-status' }, '任务运行中');
    var link = h('span', { class: 'job-done' });
    var cancelBtn = options.cancelable
      ? h('button', { class: 'btn', type: 'button' }, '取消任务')
      : null;
    var bar = h('div', { class: 'progress' + (options.indeterminate ? ' is-indeterminate' : '') },
      h('i', options.indeterminate ? { style: 'width:35%' } : {}));
    var resultLine = h('div', { class: 'muted small', style: 'margin:2px 0 6px' });
    var log = h('pre', { class: 'job-log' });
    head.appendChild(status);
    head.appendChild(link);
    if (cancelBtn) {
      cancelBtn.addEventListener('click', function () {
        cancelBtn.disabled = true;
        cancelBtn.textContent = '取消中…';
        post('/api/jobs/' + jobId + '/cancel', {}).catch(function (error) {
          toast('取消失败：' + error.message, 'error');
          cancelBtn.disabled = false;
          cancelBtn.textContent = '取消任务';
        });
      });
      head.appendChild(cancelBtn);
    }
    box.appendChild(head);
    box.appendChild(bar);
    box.appendChild(resultLine);
    box.appendChild(log);
    host.appendChild(box);

    function settle(job) {
      if (cancelBtn) cancelBtn.remove();
      if (options.onSettled) options.onSettled(job);
    }

    function tick() {
      if (!box.isConnected) return;
      api('/api/jobs/' + jobId).then(function (job) {
        if (options.clearPollErrorOnSuccess) link.replaceChildren();
        status.textContent = job.status === 'done' ? '已完成' : (job.status === 'error' ? '失败' : (job.status === 'cancelled' ? '已取消' : (job.message || '运行中')));
        var indeterminate = options.indeterminate && job.progress == null;
        bar.classList.toggle('is-indeterminate', !!indeterminate);
        bar.firstChild.style.width = indeterminate ? '35%'
          : (job.progress == null ? 30 : Math.round(job.progress * 100)) + '%';
        log.textContent = (job.logs || []).join('\n');
        if (job.status === 'done') {
          if (job.result) {
            if (job.result.summary) resultLine.textContent = job.result.summary;
            else if (job.result.exported !== undefined) {
              resultLine.textContent = '导出 ' + job.result.exported + ' 个文件' +
                (job.result.skipped ? '，跳过已存在 ' + job.result.skipped + ' 个' : '');
            }
          }
          if (job.download) {
            link.replaceChildren(h('a', {
              href: withToken(job.download), class: 'btn primary', download: ''
            }, '下载结果'));
          }
          if (onDone) onDone(job);
          settle(job);
          return;
        }
        if (job.status === 'cancelled') {
          var preserveCancelled = typeof options.preserveCancelledProgress === 'function'
            ? options.preserveCancelledProgress(job) : !!options.preserveCancelledProgress;
          if (preserveCancelled) {
            bar.classList.remove('is-indeterminate');
            if (job.progress == null) bar.firstChild.style.width = '0';
          } else bar.firstChild.style.width = '0';
          settle(job);
          return;
        }
        if (job.status === 'error') {
          var preserveError = typeof options.preserveErrorProgress === 'function'
            ? options.preserveErrorProgress(job) : !!options.preserveErrorProgress;
          if (preserveError) {
            bar.classList.remove('is-indeterminate');
            if (job.progress == null) bar.firstChild.style.width = '0';
          }
          link.replaceChildren(h('span', { class: 'badge warn' }, job.error || '任务失败'));
          settle(job);
          return;
        }
        setTimeout(tick, 700);
      }).catch(function (error) {
        status.textContent = '任务状态读取失败';
        log.textContent = error.message;
        link.replaceChildren(h('span', { class: 'badge warn' }, error.message));
        if (options.onPollError) options.onPollError(error, tick);
      });
    }
    tick();
  }

  function renderHome(host) {
    var page = h('div', { class: 'home-dashboard' });
    var updated = h('span', { class: 'muted small', role: 'status', 'aria-live': 'polite' }, '正在读取本地数据…');
    var refreshButton = h('button', { class: 'btn', type: 'button', onclick: refresh }, '刷新数据');
    var notice = h('div', { class: 'home-notice hidden', role: 'alert' });
    var body = h('div', { class: 'home-dashboard-body' });
    var hasData = false;
    var busy = false;
    page.appendChild(h('div', { class: 'home-toolbar' }, updated, refreshButton));
    page.appendChild(notice);
    page.appendChild(body);
    host.replaceChildren(page);
    if (window.DashboardDetails) window.DashboardDetails.mount(page, {
      h: h, api: api, post: post, state: state.homeDetails,
      current: function () { return page.isConnected && state.route === 'home'; },
      cycleSort: cycleSort, columnTools: columnTools, onSaved: refresh
    });

    function amount(value) {
      return value !== null && value !== undefined && Number.isFinite(Number(value))
        && Number(value) >= 0 ? fmtNumber(value) : '—';
    }

    function compact(value) {
      if (value >= 100000000) return (value / 100000000).toFixed(value % 100000000 ? 1 : 0) + '亿';
      if (value >= 10000) return (value / 10000).toFixed(value % 10000 ? 1 : 0) + '万';
      return fmtNumber(value);
    }

    function svg(tag, attrs, text) {
      var node = document.createElementNS('http://www.w3.org/2000/svg', tag);
      Object.keys(attrs || {}).forEach(function (key) { node.setAttribute(key, attrs[key]); });
      if (text !== undefined) node.textContent = text;
      return node;
    }

    function overviewCard(label, value, note, metricState, preserveNote) {
      if (metricState === 'error') { value = null; if (!preserveNote) note = '暂时无法读取，稍后刷新重试'; }
      return h('div', { class: 'stat home-stat' + (metricState === 'error' ? ' has-error' : '') },
        h('div', { class: 'label' }, label),
        h('div', { class: 'value' }, amount(value)),
        h('div', { class: 'note' }, note));
    }

    function trendChart(data) {
      var card = h('section', { class: 'card home-chart-card', 'aria-label': '新增趋势：近 7 天数据增量' },
        h('div', { class: 'home-card-head' }, h('h2', { class: 'card-title' }, '新增趋势'),
          h('span', { class: 'muted small' }, '近 7 天 ' + amount(data.week_total) + ' · 今日 ' + amount(data.today_total))));
      var labels = Array.isArray(data.labels) ? data.labels.slice(-7) : [];
      var counts = (Array.isArray(data.counts) ? data.counts.slice(-7) : []).map(function (value) {
        return Math.max(0, Number(value) || 0);
      });
      if (!labels.length || !counts.some(function (value) { return value > 0; })) {
        card.appendChild(h('div', { class: 'home-chart-empty' }, data.trend_state === 'error'
          ? '趋势数据暂时无法读取，请稍后刷新重试。' : '近 7 天还没有新增记录，完成采集或同步后刷新查看。'));
        return card;
      }
      var max = Math.max.apply(null, counts);
      var step = Math.pow(10, Math.max(0, Math.floor(Math.log10(max / 4))));
      var ceiling = Math.ceil(max / (step * 4)) * step * 4;
      var chart = svg('svg', { class: 'home-trend', width: '100%', height: 252, role: 'img',
        'aria-label': labels.map(function (label, index) { return label + '：' + amount(counts[index]); }).join('；') });
      [0, 0.5, 1].forEach(function (fraction) {
        var y = 210 - fraction * 172;
        chart.appendChild(svg('line', { x1: '12%', x2: '99%', y1: y, y2: y, class: 'home-chart-gridline' }));
        chart.appendChild(svg('text', { x: 0, y: y + 4, class: 'home-chart-label' }, compact(ceiling * fraction)));
      });
      var gap = 84 / labels.length;
      labels.forEach(function (label, index) {
        var value = counts[index] || 0;
        var x = 14 + gap * (index + 0.5);
        var height = value / ceiling * 172;
        var bar = svg('rect', { x: (x - gap * 0.29) + '%', y: 210 - height,
          width: (gap * 0.58) + '%', height: height, rx: 3, class: 'home-trend-bar' });
        bar.appendChild(svg('title', {}, label + '：' + amount(value)));
        chart.appendChild(bar);
        chart.appendChild(svg('text', { x: x + '%', y: 200 - height, 'text-anchor': 'middle', class: 'home-chart-value' }, compact(value)));
        chart.appendChild(svg('text', { x: x + '%', y: 236, 'text-anchor': 'middle', class: 'home-chart-label' }, label));
      });
      card.appendChild(chart);
      card.appendChild(h('div', { class: 'muted small home-chart-note' + (data.trend_state === 'error' ? ' home-data-warning' : '') },
        (data.trend_state === 'error' ? '部分数据读取失败，统计不完整。' : '')
        + (data.trend_note || '按各来源的本地记录日期汇总')));
      return card;
    }

    function sourceChart(data) {
      var names = { bilibili: '哔哩哔哩', douyin: '抖音', weibo: '微博', xiaohongshu: '小红书',
        kuaishou: '快手', weibo_chaohua: '微博超话', tcdoc: '腾讯文档', assets: '资源文件',
        acfun: 'AcFun', baidu: '百度', wechat: '微信公众号', qq: 'QQ', youtube: 'YouTube' };
      var entries = Object.keys(data.by_source || {}).map(function (key) {
        return { label: (data.source_labels || {})[key] || names[key] || key,
          value: Math.max(0, Number(data.by_source[key]) || 0) };
      }).filter(function (item) { return item.value > 0; }).sort(function (a, b) { return b.value - a.value; });
      var total = entries.reduce(function (sum, item) { return sum + item.value; }, 0);
      var incomplete = ['platform_items', 'chaohua_posts', 'tcdoc_rows', 'asset_files'].some(function (key) {
        return (data.stat_states || {})[key] === 'error';
      });
      var card = h('section', { class: 'card home-chart-card', 'aria-label': '内容分布' },
        h('div', { class: 'home-card-head' }, h('h2', { class: 'card-title' }, '内容分布'),
          h('span', { class: 'muted small' }, (incomplete ? '已读取 ' : '共 ') + amount(total) + ' 条')));
      if (!total) {
        card.appendChild(h('div', { class: 'home-chart-empty' + (incomplete ? ' home-data-warning' : '') }, incomplete
          ? '部分来源读取失败，暂时无法汇总完整分布。' : '还没有可汇总的内容，完成采集或资源登记后刷新查看。'));
        return card;
      }
      var chart = svg('svg', { class: 'home-donut', viewBox: '0 0 200 200', role: 'img',
        'aria-label': entries.map(function (item) { return item.label + '：' + amount(item.value); }).join('；') });
      chart.appendChild(svg('circle', { cx: 100, cy: 100, r: 72, class: 'home-donut-track' }));
      var legend = h('ul', { class: 'home-source-legend' });
      var offset = 0;
      entries.forEach(function (item, index) {
        var percent = item.value / total * 100;
        var ring = svg('circle', { cx: 100, cy: 100, r: 72, pathLength: 100,
          'stroke-dasharray': percent + ' ' + (100 - percent), 'stroke-dashoffset': -offset,
          transform: 'rotate(-90 100 100)', class: 'home-donut-ring home-series-' + (index % 6) });
        ring.appendChild(svg('title', {}, item.label + '：' + amount(item.value) + '（' + percent.toFixed(1) + '%）'));
        chart.appendChild(ring);
        offset += percent;
        legend.appendChild(h('li', {},
          h('span', { class: 'home-source-dot home-series-' + (index % 6), 'aria-hidden': 'true' }),
          h('span', { class: 'home-source-name' }, item.label),
          h('span', { class: 'home-source-value' }, amount(item.value)),
          h('span', { class: 'muted home-source-percent' }, percent.toFixed(1) + '%')));
      });
      chart.appendChild(svg('text', { x: 100, y: 95, 'text-anchor': 'middle', class: 'home-donut-caption' }, '来源总量'));
      chart.appendChild(svg('text', { x: 100, y: 121, 'text-anchor': 'middle', class: 'home-donut-total' }, compact(total)));
      card.appendChild(h('div', { class: 'home-source-body' }, chart, legend));
      if (incomplete) card.appendChild(h('div', { class: 'small home-data-warning' }, '部分来源读取失败，分布统计不完整。'));
      return card;
    }

    function renderData(data) {
      var stats = data.stats;
      var metricStates = data.stat_states || {};
      var siteReady = !!stats.site_collected;
      var siteNote = siteReady ? [stats.site_scope, stats.site_date].filter(Boolean).join(' · ') : '尚未采集访问统计';
      var docMetrics = data.doc_metrics || {};
      function docMetricNote(name) {
        var note = docMetrics.note || '本地未绑定账户历史暂不可读取';
        var known = (docMetrics.coverage || {})[name];
        if (stats.doc_count != null && known != null) {
          note += ' · 已记录此项 ' + amount(known) + ' / ' + amount(stats.doc_count) + ' 份文档';
          if (stats['doc_' + name] == null) note += '；部分文档尚未记录此项，合计暂不可用';
        }
        return note;
      }
      var cards = h('div', { class: 'home-overview' },
        overviewCard('平台内容', stats.platform_items, data.platform_note || '各平台已入库内容', metricStates.platform_items),
        overviewCard('微博超话帖子', stats.chaohua_posts, '去重后的本地帖子', metricStates.chaohua_posts),
        overviewCard('腾讯文档行', stats.tcdoc_rows, '已同步的本地表格记录', metricStates.tcdoc_rows),
        overviewCard('资源归档', stats.asset_files, '资产索引已登记条目', metricStates.asset_files),
        overviewCard('文档浏览量', stats.doc_views, docMetricNote('views'), metricStates.doc_views, true),
        overviewCard('文档成员数', stats.doc_members, docMetricNote('members'), metricStates.doc_members, true),
        overviewCard('已查看人数', stats.doc_readers, docMetricNote('readers'), metricStates.doc_readers, true),
        overviewCard('追踪账号', stats.tracked_accounts, '共配置 ' + amount(stats.tracked_total) + ' 个追踪账号', metricStates.tracked_accounts),
        overviewCard('站点访客', siteReady ? stats.site_visitors : null, siteNote, metricStates.site_visitors),
        overviewCard('站点会话', siteReady ? stats.site_sessions : null, siteNote, metricStates.site_sessions),
        overviewCard('站点浏览量', siteReady ? stats.site_pageviews : null, siteNote, metricStates.site_pageviews),
        overviewCard('站点在线', siteReady ? stats.site_online : null, siteReady ? '最近一次本地快照' : siteNote, metricStates.site_online));
      var sections = h('div', { class: 'home-sections' });
      (Array.isArray(data.sections) ? data.sections : []).forEach(function (section) {
        var metrics = h('dl', { class: 'home-metric-list' });
        (Array.isArray(section.metrics) ? section.metrics : []).forEach(function (metric) {
          var note = metric.note || (metric.state === 'error' ? '暂时无法读取，稍后刷新重试'
            : (metric.state === 'empty' ? '尚无本地记录' : ''));
          var value = metric.state === 'error' ? null : metric.value;
          metrics.appendChild(h('div', { class: 'home-metric-row' + (metric.state === 'error' ? ' has-error' : '') },
            h('dt', {}, h('span', { class: 'home-metric-label' }, metric.label),
              note ? h('span', { class: 'home-metric-note' }, note) : null),
            h('dd', {}, h('span', { class: 'home-metric-value' }, amount(value)),
              metric.unit ? h('span', { class: 'home-metric-unit' }, metric.unit) : null)));
        });
        sections.appendChild(h('section', { class: 'card home-section-card' },
          h('h2', { class: 'card-title' }, section.title),
          section.note ? h('div', { class: 'muted small home-section-note' }, section.note) : null, metrics));
      });
      body.replaceChildren(cards, h('div', { class: 'home-charts' }, trendChart(data), sourceChart(data)), sections);
      updated.textContent = data.generated_at ? '更新于 ' + data.generated_at : '已读取本地数据';
    }

    function refresh() {
      if (busy) return;
      busy = true;
      refreshButton.disabled = true;
      refreshButton.textContent = '刷新中…';
      page.setAttribute('aria-busy', 'true');
      notice.classList.add('hidden');
      if (!hasData) setLoading(body, '正在汇总本地数据…');
      api('/api/dashboard/overview').then(function (data) {
        if (!page.isConnected) return;
        if (!data || typeof data.stats !== 'object' || data.stats === null) throw new Error('invalid overview');
        renderData(data);
        hasData = true;
      }).catch(function () {
        if (!page.isConnected) return;
        if (!hasData) body.replaceChildren();
        updated.textContent = hasData ? '当前显示上次读取的数据' : '本地数据读取失败';
        notice.replaceChildren(
          h('span', {}, '读取失败，请确认服务仍在运行后重试。'),
          h('button', { class: 'btn', type: 'button', onclick: refresh }, '重试'));
        notice.classList.remove('hidden');
      }).finally(function () {
        busy = false;
        if (!page.isConnected) return;
        refreshButton.disabled = false;
        refreshButton.textContent = '刷新数据';
        page.setAttribute('aria-busy', 'false');
      });
    }
    refresh();
  }

  function renderInfoAccounts(root) {
    window.renderInfoAccountCollection(root, {
      h: h, api: api, post: post, watchJob: watchJob, state: state.info_accounts,
      cycleSort: cycleSort, sortRows: sortRows, columnTools: columnTools,
      isCurrent: function () { return state.route === 'info_accounts'; }
    });
  }

  function renderInfoTools(root) {
    root.replaceChildren();
    var TABS = [['comments', '视频评论'], ['bili', 'B站资源'],
      ['wechat', '公众号文章'], ['emoji', '抖音表情'], ['fans', '乐迷团统计']];
    var tabs = h('div', { class: 'tabs' });
    var host = h('div');
    TABS.forEach(function (item) {
      tabs.appendChild(h('button', {
        class: 'tab' + (state.artifacts.tab === item[0] ? ' active' : ''),
        type: 'button',
        onclick: function () {
          state.artifacts.tab = item[0];
          tabs.querySelectorAll('.tab').forEach(function (button, index) {
            button.classList.toggle('active', TABS[index][0] === item[0]);
          });
          load();
        }
      }, item[1]));
    });
    root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
      h('div', { class: 'muted small' },
        '视频评论 / 公众号文章可直接抓取导出；抖音表情可累积拉取并下载 ZIP；'
        + '乐迷团可抓取今日听歌与成员统计。'
        + '下方列表读取本地导出产物。')));
    root.appendChild(tabs);
    root.appendChild(host);

    function preview(kind, rel) {
      var overlay = h('div', { class: 'preview-overlay' });
      overlay.addEventListener('click', function (event) {
        if (event.target === overlay) overlay.remove();
      });
      overlay.appendChild(h('div', { class: 'preview-box' },
        h('div', { class: 'preview-caption' },
          h('span', null, rel),
          h('button', {
            class: 'btn mini', type: 'button',
            onclick: function () { overlay.remove(); }
          }, '关闭')),
        h('div', { class: 'preview-body' },
          h('img', {
            alt: '',
            src: '/api/tools/artifacts/preview?kind='
              + encodeURIComponent(kind) + '&rel=' + encodeURIComponent(rel)
              + '&token=' + encodeURIComponent(token)
          }))));
      document.body.appendChild(overlay);
    }

    function fileRow(kind, file) {
      var actions = [];
      if (kind === 'comments' && file.name === 'comments.json') {
        actions.push(h('button', {
          class: 'btn mini', type: 'button',
          onclick: function () {
            window.openSavedCommentsResults({
              h: h, post: post, toast: toast, watchJob: watchJob
            }, file.rel);
          }
        }, '再次筛选'));
      }
      if (file.is_image) {
        actions.push(h('button', {
          class: 'btn mini', type: 'button',
          onclick: function () { preview(kind, file.rel); }
        }, '预览'));
      }
      actions.push(h('a', {
        class: 'btn mini',
        href: '/api/tools/artifacts/file?kind=' + encodeURIComponent(kind)
          + '&rel=' + encodeURIComponent(file.rel)
          + '&token=' + encodeURIComponent(token)
      }, '下载'));
      return h('div', { class: 'artifact-row' },
        h('span', { class: 'artifact-name', title: file.rel }, file.name),
        h('span', { class: 'muted small' }, fmtBytes(file.size)),
        actions);
    }

    function commentsCard(reload) {
      return window.createVideoCommentsCard({
        h: h, post: post, toast: toast, watchJob: watchJob, reload: reload
      });
    }

    function wechatCard(reload) {
      var page = h('div');
      page.appendChild(window.createWechatLibraryCard({
        h: h, api: api, post: post, toast: toast, watchJob: watchJob,
        downloadPost: downloadPost, reload: reload
      }));
      var desktopPanel = h('div');
      renderDesktopOnly(desktopPanel, '文章自动检测',
        '自动检测仅在桌面端提供；此页继续使用当前短期阅读状态。');
      page.appendChild(desktopPanel);
      return page;
    }

    function biliCard(reload) {
      var modeSel = h('select', { class: 'select' },
        h('option', { value: 'emote' }, '表情包'),
        h('option', { value: 'garb' }, '装扮'),
        h('option', { value: 'up' }, '用户空间'),
        h('option', { value: 'room' }, '直播间资源'));
      var modeHost = h('div', { style: 'margin-top:8px' });
      var jobHost = h('div');

      function renderRoom() {
        modeHost.replaceChildren(window.createBiliRoomResources({
          h: h, api: api, post: post, toast: toast, watchJob: watchJob
        }));
      }

      function jobRun(path, body, label) {
        post(path, body).then(function (result) {
          watchJob(jobHost, result.job, function (job) {
            var outcome = job.result || {};
            toast(outcome.summary || (label + '完成'), 'success');
            reload();
          }, {
            cancelable: true,
            onSettled: function (job) {
              if (job.status === 'error') {
                toast(label + '失败：' + (job.error || '未知错误'), 'error');
              }
            }
          });
        }).catch(function (error) {
          toast(label + '失败：' + error.message, 'error');
        });
      }

      function renderEmote() {
        var keyword = h('input', {
          class: 'input grow', placeholder: '包名关键字，留空列出全部'
        });
        var searchBtn = h('button', { class: 'btn', type: 'button' }, '搜索');
        var listHost = h('div', { style: 'margin-top:8px' });
        var selected = new Set();
        var dlBtn = h('button', {
          class: 'btn primary', type: 'button', disabled: true
        }, '下载选中');
        var info = h('div', { class: 'muted small', style: 'margin-top:6px' });
        function syncDl() {
          dlBtn.disabled = selected.size === 0;
          dlBtn.textContent = '下载选中' + (selected.size
            ? '（' + selected.size + ' 个包）' : '');
        }
        function search() {
          searchBtn.disabled = true;
          info.textContent = '正在读取表情包列表…';
          post('/api/tools/bili/emote/search', { keyword: keyword.value.trim() })
            .then(function (data) {
              searchBtn.disabled = false;
              selected.clear();
              syncDl();
              var items = data.items || [];
              info.textContent = '共 ' + fmtNumber(data.total) + ' 个表情包'
                + (data.truncated ? '（仅列前 ' + items.length + ' 个）' : '')
                + ' · 勾选后下载到「B站资源/表情包」';
              if (!items.length) {
                listHost.replaceChildren(empty('没有匹配的表情包。'));
                return;
              }
              var head = h('tr', null, h('th', { style: 'width:32px' }, ''),
                h('th', null, '表情包'), h('th', null, '更新时间'));
              var body = h('tbody');
              items.forEach(function (item) {
                var check = h('input', { type: 'checkbox' });
                check.addEventListener('change', function () {
                  if (check.checked) selected.add(item.id);
                  else selected.delete(item.id);
                  syncDl();
                });
                body.appendChild(h('tr', null,
                  h('td', null, check),
                  h('td', { class: 'ellipsis', title: item.id }, item.name || item.id),
                  h('td', { class: 'muted small' }, item.mtime || '-')));
              });
              listHost.replaceChildren(h('div', { class: 'table-wrap' },
                h('table', { class: 'db-table' }, h('thead', null, head), body)));
            }).catch(function (error) {
              searchBtn.disabled = false;
              info.textContent = '';
              toast('搜索失败：' + error.message, 'error');
            });
        }
        searchBtn.addEventListener('click', search);
        dlBtn.addEventListener('click', function () {
          if (!selected.size) return;
          var ids = Array.from(selected);
          dlBtn.disabled = true;
          jobRun('/api/tools/bili/emote/download', { ids: ids }, '表情包下载');
        });
        modeHost.replaceChildren(
          h('div', { class: 'toolbar' }, keyword, searchBtn, dlBtn),
          info, listHost);
        search();
      }

      function renderIdInput(mode) {
        var isGarb = mode === 'garb';
        var input = h('input', {
          class: 'input grow',
          placeholder: isGarb
            ? '装扮 item_id 或装扮链接（如 107423）'
            : 'UP 主 UID 或空间链接（如 470880931）'
        });
        var btn = h('button', { class: 'btn primary', type: 'button' },
          isGarb ? '下载装扮素材' : '下载空间资源');
        btn.addEventListener('click', function () {
          var value = input.value.trim();
          if (!value) {
            toast(isGarb ? '请填写装扮 ID' : '请填写 UP 主 UID', 'warning');
            return;
          }
          btn.disabled = true;
          jobRun(isGarb ? '/api/tools/bili/garb/download'
                        : '/api/tools/bili/up/download',
            isGarb ? { item_id: value } : { uid: value },
            isGarb ? '装扮下载' : '空间资源下载');
          setTimeout(function () { btn.disabled = false; }, 1500);
        });
        modeHost.replaceChildren(
          h('div', { class: 'toolbar' }, input, btn),
          h('div', { class: 'muted small', style: 'margin-top:6px' },
            isGarb
              ? '按桌面端同一份清单下载（背景 / 表情包 / 皮肤 / 头像框等）。'
              : '下载头像、空间横幅、App 端背景、投稿封面、充电表情、收藏集封面等。'));
      }

      modeSel.addEventListener('change', function () {
        if (modeSel.value === 'emote') renderEmote();
        else if (modeSel.value === 'room') renderRoom();
        else renderIdInput(modeSel.value);
      });
      renderEmote();
      return h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title' }, 'B站资源下载'),
        h('div', { class: 'toolbar', style: 'margin-top:8px' },
          h('span', { class: 'muted small' }, '类型'), modeSel,
          h('span', { class: 'muted small' },
            '按类型抓取与下载资源；直播间资源可勾选生成 ZIP。')),
        modeHost, jobHost);
    }

    function emojiCard(reload) {
      return window.createDouyinEmojiCard({
        h: h, api: api, post: post, toast: toast, watchJob: watchJob, reload: reload
      });
    }

    function fansCard() {
      var card = h('div', { class: 'card', style: 'margin-bottom:12px' });
      var input = h('input', {
        class: 'input grow', placeholder: '歌手 ID、歌手名或主页链接，默认封茗囧菌',
        value: '封茗囧菌'
      });
      var btn = h('button', { class: 'btn primary', type: 'button' }, '抓取统计');
      var jobHost = h('div');
      var listHost = h('div', { style: 'margin-top:8px' });
      function fansMetric(row, key) {
        var text = fmtNumber(row[key]);
        var change = row.changes && row.changes[key];
        if (!change) return text;
        var node = h('span', { class: change > 0 ? 'delta-up' : 'delta-down' },
          text + ' ' + (change > 0 ? '↑' : '↓') + fmtNumber(Math.abs(change)));
        if (row.previous_at) node.setAttribute('title', '与前次抓取 ' + row.previous_at + ' 比较');
        return node;
      }
      function loadList() {
        setLoading(listHost, '正在读取本地乐迷团快照…');
        api('/api/netease-fans').then(function (data) {
          if (state.route !== 'info_tools' || state.artifacts.tab !== 'fans') return;
          var rows = (data && data.snapshots) || [];
          listHost.replaceChildren();
          if (!rows.length) {
            listHost.appendChild(h('div', { class: 'muted small' },
              '暂无乐迷团统计快照。'));
            return;
          }
          var head = h('tr', null,
            h('th', null, '歌手'), h('th', null, '乐迷团'),
            h('th', null, '今日听歌'), h('th', null, '今日笔记'),
            h('th', null, '成员数'), h('th', null, '活跃成员'),
            h('th', null, '本周新增'), h('th', null, '抓取时间'));
          var body = h('tbody');
          rows.forEach(function (row) {
            body.appendChild(h('tr', null,
              h('td', null, row.artist),
              h('td', { class: 'ellipsis', title: row.group }, row.group),
              h('td', null, fansMetric(row, 'played_song_uv')),
              h('td', null, fansMetric(row, 'fans_note_uv')),
              h('td', null, fansMetric(row, 'total_members')),
              h('td', null, fansMetric(row, 'active_members')),
              h('td', null, fansMetric(row, 'new_members_week')),
              h('td', { class: 'muted small' }, row.fetched_at || '-')));
          });
          listHost.appendChild(h('div', { class: 'table-wrap' },
            h('table', { class: 'db-table' }, h('thead', null, head), body)));
          if (data.note) {
            listHost.appendChild(h('div', {
              class: 'muted small', style: 'margin-top:6px'
            }, data.note));
          }
        }).catch(function (error) {
          setError(listHost, error, loadList);
        });
      }
      function submit() {
        var artist = input.value.trim();
        if (!artist) {
          toast('请输入歌手 ID 或主页链接', 'warning');
          return;
        }
        if (!window.confirm('抓取该歌手的乐迷团统计并保存本地快照？')) return;
        btn.disabled = true;
        post('/api/netease-fans/fetch', {
          artist: artist, confirmed: true
        }).then(function (result) {
          watchJob(jobHost, result.job, function (job) {
            var outcome = job.result || {};
            toast(outcome.summary || '乐迷团统计已保存', 'success');
            loadList();
          }, {
            cancelable: true,
            onSettled: function (job) {
              btn.disabled = false;
              if (job.status === 'error') {
                toast('抓取失败：' + (job.error || '未知错误'), 'error');
              }
            }
          });
        }).catch(function (error) {
          btn.disabled = false;
          toast('抓取失败：' + error.message, 'error');
        });
      }
      btn.addEventListener('click', submit);
      input.addEventListener('keydown', function (event) {
        if (event.key === 'Enter') submit();
      });
      card.appendChild(h('div', { class: 'toolbar' }, input, btn));
      card.appendChild(h('div', { class: 'muted small', style: 'margin-top:8px' },
        '输入网易云歌手 ID、歌手名或主页链接（默认封茗囧菌），读取今日听歌人数、今日发布笔记人数与成员统计；'
        + '今日两项需登录，未登录可能为 0。'));
      card.appendChild(jobHost);
      card.appendChild(listHost);
      loadList();
      return card;
    }

    function load() {
      host.replaceChildren();
      if (state.artifacts.tab === 'fans') {
        host.appendChild(fansCard());
        return;
      }
      if (state.artifacts.tab === 'comments') host.appendChild(commentsCard(load));
      else if (state.artifacts.tab === 'wechat') host.appendChild(wechatCard(load));
      else if (state.artifacts.tab === 'bili') host.appendChild(biliCard(load));
      else if (state.artifacts.tab === 'emoji') host.appendChild(emojiCard(load));
      var listHost = h('div');
      host.appendChild(listHost);
      setLoading(listHost, '正在读取本地产物…');
      api('/api/tools/artifacts?kind=' + encodeURIComponent(state.artifacts.tab))
        .then(function (data) {
          listHost.replaceChildren();
          var groups = data.groups || [];
          var images = groups.reduce(function (sum, group) {
            return sum + (group.images || 0);
          }, 0);
          listHost.appendChild(h('div', {
            class: 'muted small', style: 'margin-bottom:8px'
          }, '共 ' + groups.length + ' 组 · ' + fmtNumber(data.total)
            + ' 个文件 · 图片 ' + fmtNumber(images)));
          if (!groups.length) {
            listHost.appendChild(empty(state.artifacts.tab === 'wechat'
              ? '暂无公众号导出文件。' : (data.note || '暂无产物。')));
            return;
          }
          groups.forEach(function (group) {
            var card = h('div', { class: 'card', style: 'margin-bottom:12px' });
            card.appendChild(h('div', { class: 'toolbar' },
              h('span', { class: 'row-title' }, group.name),
              h('span', { class: 'muted small' },
                fmtNumber(group.total) + ' 个文件 · 图片 '
                + fmtNumber(group.images))));
            var list = h('div', { class: 'artifact-list' });
            (group.files || []).slice(0, 30).forEach(function (file) {
              list.appendChild(fileRow(data.kind, file));
            });
            card.appendChild(list);
            if (group.total > 30) {
              card.appendChild(h('div', {
                class: 'muted small', style: 'margin-top:6px'
              }, '仅显示前 30 个文件，共 ' + fmtNumber(group.total) + ' 个。'));
            }
            listHost.appendChild(card);
          });
        }).catch(function (error) {
          setError(listHost, error, load);
        });
    }
    load();
  }

  function createCollectedDownloadUI(page, cap, changed, current) {
    cap = cap || {};
    var valid = cap.available === true && Array.isArray(cap.qualities)
      && cap.qualities.length > 0 && cap.qualities.length <= 12
      && cap.qualities.every(function (v) { return typeof v === 'string' && v.length <= 30; })
      && Array.isArray(cap.threads) && cap.threads.length > 0
      && cap.threads.every(function (v) { return Number.isInteger(v) && [1, 2, 4, 8, 16, 32, 64].indexOf(v) >= 0; })
      && cap.qualities.indexOf(cap.default_quality) >= 0 && cap.threads.indexOf(cap.default_threads) >= 0
      && Number.isInteger(cap.max_records) && cap.max_records > 0 && cap.max_records <= 500;
    var quality = h('select', { class: 'input', 'aria-label': '下载画质', style: 'width:140px;max-width:100%' });
    var threads = h('select', { class: 'input', 'aria-label': '下载线程', style: 'width:140px;max-width:100%' });
    if (valid) {
      cap.qualities.forEach(function (v) { quality.appendChild(h('option', { value: v }, v)); });
      cap.threads.forEach(function (v) { threads.appendChild(h('option', { value: String(v) }, String(v))); });
      var draft = state.collected.downloadDraft || {};
      quality.value = cap.qualities.indexOf(draft.quality) >= 0 ? draft.quality : cap.default_quality;
      threads.value = String(cap.threads.indexOf(draft.threads) >= 0 ? draft.threads : cap.default_threads);
    }
    function draftChanged() { state.collected.downloadDraft = { quality: quality.value, threads: Number(threads.value) }; }
    quality.addEventListener('change', draftChanged); threads.addEventListener('change', draftChanged);
    [quality, threads].forEach(function (field) { field.addEventListener('wheel', function () { field.blur(); }); });
    var note = h('div', { class: 'muted small', style: 'overflow-wrap:anywhere' }, valid
      ? [cap.thread_note, cap.quality_note, cap.unsupported_note].filter(Boolean).join(' ')
      : '受控下载能力不可用，请刷新概览后重试。');
    var controls = h('div', {}, h('div', { class: 'toolbar' },
      h('label', { class: 'check' }, '下载画质', quality),
      h('label', { class: 'check' }, '下载线程', threads)), note);
    var host = h('div', { 'data-download-status': '', 'aria-live': 'polite' });
    var markerKey = 'webui-collected-download-v1';
    if (!state.collected.downloadTask) {
      try {
        var rawMarker = sessionStorage.getItem(markerKey);
        if (rawMarker !== null) {
          var marker = JSON.parse(rawMarker);
          var known = marker && typeof marker === 'object' && !Array.isArray(marker)
            && typeof marker.job === 'string' && /^[0-9a-f]{12}$/.test(marker.job)
            && Number.isInteger(marker.count) && marker.count > 0 && marker.count <= cap.max_records;
          state.collected.downloadTask = { phase: known ? 'running' : 'unknown', job: known ? marker.job : '', count: known ? marker.count : 0 };
        }
      } catch (ignored) { state.collected.downloadTask = { phase: 'unknown', job: '', count: 0 }; }
    }
    function remember(task) {
      try { sessionStorage.setItem(markerKey, JSON.stringify({ job: task.job || '', count: task.count || 0 })); return true; }
      catch (ignored) { return false; }
    }
    function forget() { try { sessionStorage.removeItem(markerKey); } catch (ignored) {} }
    function active(task) { return !!task && ['submitting', 'running', 'unknown'].indexOf(task.phase) >= 0; }
    var dialogOpen = false;
    function locked() { return dialogOpen || active(state.collected.downloadTask); }
    function busy() { return !valid || locked(); }
    function sync() {
      quality.disabled = threads.disabled = busy();
      if (current()) changed();
    }
    function receipt(result, status) {
      var box = h('div', { class: 'card', 'data-download-receipt': '', style: 'margin-top:12px;overflow-wrap:anywhere' });
      var complete = result && result.complete === true && status === 'done';
      box.appendChild(h('div', { class: 'row-title' }, complete ? '下载已完成' : status === 'cancelled' ? '下载已取消，已完成文件保留' : '下载未完整完成，请核对逐项回执'));
      if (!result || typeof result !== 'object' || Array.isArray(result)) {
        box.appendChild(h('div', { class: 'muted small' }, '任务已经结束，但下载回执不可用；请核对服务端文件。'));
      } else {
        box.appendChild(h('div', {}, String(result.summary || '请按逐项回执核对已完成和未完成内容。')));
        if (Array.isArray(result.files)) {
          var labels = { downloaded: '已下载', skipped: '已跳过', failed: '失败', unsupported: '不支持', cancelled: '已取消', unstarted: '未开始', published_unverified: '已发布待核对' };
          var files = result.files.slice(0, 2000), at = 0;
          var more = h('button', { type: 'button', class: 'btn', style: 'margin-top:8px' }, '显示更多回执');
          box.appendChild(more);
          function drawFiles() {
            var end = Math.min(at + 20, files.length);
            for (; at < end; at++) {
              var file = files[at];
              if (!file || typeof file !== 'object') continue;
              box.insertBefore(h('div', { class: 'small', style: 'margin-top:4px;overflow-wrap:anywhere' },
                (labels[file.status] || '待核对') + ' · ' + String(file.name || ('条目 ' + (Number.isInteger(file.record) && file.record >= 0 ? file.record + 1 : at + 1)))
                + (file.message ? ' · ' + String(file.message) : '')), more);
            }
            more.hidden = at >= files.length;
            more.textContent = '显示更多回执（已显示 ' + at + ' / ' + files.length + '）';
          }
          more.addEventListener('click', drawFiles); drawFiles();
          if (result.files.length > files.length) box.appendChild(h('div', { class: 'muted small' }, '另有回执超过页面预算，请保留任务编号核对完整回执。'));
        }
      }
      return box;
    }
    var timer = null;
    function draw() {
      if (!current()) return;
      clearTimeout(timer); host.replaceChildren();
      var task = state.collected.downloadTask;
      if (!task) { sync(); return; }
      if (task.phase === 'settled') { host.appendChild(receipt(task.result, task.status)); sync(); return; }
      var box = h('div', { class: 'job', style: 'margin-top:12px;overflow-wrap:anywhere' });
      var message = h('span', { class: 'job-status' });
      var bar = h('div', { class: 'progress is-indeterminate' }, h('i', { style: 'width:35%' }));
      box.appendChild(message);
      if (task.phase === 'unknown') {
        message.textContent = '下载提交结果未确认，可能已经开始。本页已锁定重复提交；请先在服务端核对本次下载。';
        box.appendChild(h('div', { class: 'muted small' }, '当前接口没有按提交标识查询任务的能力，页面不会自动重发下载请求。'));
      } else if (task.phase === 'submitting') {
        message.textContent = '正在提交 ' + task.count + ' 条下载…'; box.appendChild(bar);
      } else {
        message.textContent = task.pollError || task.message || '下载进行中';
        box.appendChild(h('div', { class: 'muted small' }, '任务编号：' + task.job)); box.appendChild(bar);
        if (Number.isFinite(task.progress)) { bar.classList.remove('is-indeterminate'); bar.firstChild.style.width = Math.round(Math.max(0, Math.min(1, task.progress)) * 100) + '%'; }
        var cancel = h('button', { class: 'btn', type: 'button', disabled: !!task.cancelRequested }, task.cancelRequested ? '取消中…' : '取消任务');
        cancel.addEventListener('click', function () {
          if (task !== state.collected.downloadTask || task.cancelRequested || !current()) return;
          task.cancelRequested = true; draw();
          post('/api/jobs/' + task.job + '/cancel', {}).then(function () {
            if (task === state.collected.downloadTask && current()) poll(task);
          }).catch(function () {
            if (task !== state.collected.downloadTask) return;
            task.pollError = '取消结果未确认，请重新读取任务状态；不会自动重发取消请求。'; if (current()) draw();
          });
        });
        box.appendChild(h('div', { class: 'toolbar', style: 'margin-top:8px' }, cancel,
          h('button', { class: 'btn', type: 'button', onclick: function () { poll(task); } }, '重新读取任务状态')));
        if (task.logs) box.appendChild(h('pre', { class: 'job-log' }, task.logs));
      }
      host.appendChild(box); sync();
    }
    function poll(task) {
      if (!current() || task !== state.collected.downloadTask || task.phase !== 'running' || task.polling) return;
      clearTimeout(timer); task.polling = true;
      var pollSequence = task.pollSequence = (task.pollSequence || 0) + 1;
      api('/api/jobs/' + task.job).then(function (job) {
        if (task !== state.collected.downloadTask || pollSequence !== task.pollSequence) return;
        task.polling = false;
        if (!job || job.id !== task.job || job.kind !== 'collected_download' || ['queued', 'pending', 'running', 'done', 'error', 'cancelled'].indexOf(job.status) < 0) throw new Error('下载任务回执不匹配');
        task.pollError = ''; task.message = job.message; task.progress = job.progress;
        task.logs = Array.isArray(job.logs) ? job.logs.slice(-300).join('\n') : '';
        if (['done', 'error', 'cancelled'].indexOf(job.status) >= 0) { task.phase = 'settled'; task.status = job.status; task.result = job.result; forget(); }
        if (!current()) return;
        draw(); if (task.phase === 'running') timer = setTimeout(function () { poll(task); }, 700);
      }).catch(function () {
        if (task !== state.collected.downloadTask || pollSequence !== task.pollSequence) return;
        task.polling = false;
        task.pollError = '下载状态读取失败，任务可能仍在进行。请重新读取，页面不会重新提交下载。'; if (current()) draw();
      });
    }
    function submit(keys, selectedQuality, selectedThreads) {
      var task = { phase: 'submitting', job: '', count: keys.length };
      if (!remember(task)) { host.replaceChildren(empty('下载未提交：无法保留本次提交状态，请允许会话存储后重试。')); return; }
      state.collected.downloadTask = task; draw();
      post('/api/collected/download', { keys: keys.slice(), quality: selectedQuality, threads: selectedThreads }).then(function (data) {
        if (task !== state.collected.downloadTask) return;
        if (!data || typeof data.job !== 'string' || !/^[0-9a-f]{12}$/.test(data.job)) throw new Error('任务编号缺失');
        task.phase = 'running'; task.job = data.job; remember(task); if (current()) { draw(); poll(task); }
      }).catch(function () { if (task !== state.collected.downloadTask) return; task.phase = 'unknown'; remember(task); if (current()) draw(); });
    }
    function start(keys) {
      if (busy() || !current()) return;
      var threadValue = Number(threads.value);
      if (!Array.isArray(keys) || !keys.length || keys.length > cap.max_records
          || keys.some(function (key) { return typeof key !== 'string' || !key || key.length > 2048 || /[\u0000-\u001f\u007f]/.test(key); })
          || new Set(keys).size !== keys.length || cap.qualities.indexOf(quality.value) < 0
          || !Number.isInteger(threadValue) || String(threadValue) !== threads.value || cap.threads.indexOf(threadValue) < 0) {
        host.replaceChildren(empty('下载未提交：请选择有效条目、画质和线程；一次最多 ' + cap.max_records + ' 条。')); return;
      }
      var selectedQuality = quality.value, selectedThreads = threadValue, confirmedKeys = keys.slice(); draftChanged();
      var dialog = h('dialog', { style: 'max-width:calc(100vw - 32px);width:520px;background:var(--panel);color:var(--text);border:1px solid var(--border);border-radius:12px;padding:16px' });
      var cancel = h('button', { class: 'btn', type: 'button', autofocus: true }, '取消');
      var proceed = h('button', { class: 'btn primary', type: 'button' }, '开始下载');
      dialog.appendChild(h('div', { class: 'row-title' }, '下载勾选媒体'));
      dialog.appendChild(h('p', {}, '将下载 ' + keys.length + ' 条记录，画质「' + selectedQuality + '」，最多 ' + selectedThreads + ' 个文件并行，保存到服务端导出目录。已有同名文件保留；不支持的画质或格式会明确失败。'));
      dialog.appendChild(h('div', { class: 'toolbar', style: 'justify-content:flex-end' }, cancel, proceed));
      dialogOpen = true; sync();
      function close() { dialog.close(); dialog.remove(); dialogOpen = false; sync(); }
      cancel.addEventListener('click', close);
      dialog.addEventListener('cancel', function (event) { event.preventDefault(); close(); });
      dialog.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); close(); } });
      proceed.addEventListener('click', function () { if (!valid || active(state.collected.downloadTask) || !current()) { close(); return; } proceed.disabled = true; close(); submit(confirmedKeys, selectedQuality, selectedThreads); });
      page.appendChild(dialog); dialog.showModal(); cancel.focus();
    }
    return { controls: controls, host: host, busy: busy, locked: locked, start: start,
      restore: function () { draw(); var task = state.collected.downloadTask; if (task && task.phase === 'running') { task.pollSequence = (task.pollSequence || 0) + 1; task.polling = false; poll(task); } } };
  }

  function renderCollected(root) {
    var generation = (state.collected.generation || 0) + 1;
    state.collected.generation = generation;
    function current() { return root.isConnected && state.route === 'collected' && generation === state.collected.generation; }
    setLoading(root, '正在读取采集结果概览…');
    api('/api/collected/overview').then(function (overview) {
      if (!current()) return;
      state.collected.overview = overview;
      if (!state.collected.formats.size) {
        overview.formats.forEach(function (fmt) { state.collected.formats.add(fmt); });
      }
      var jobHost = h('div');
      var info = h('span', { class: 'muted small' });
      var search = h('input', {
        class: 'input grow', placeholder: '搜索标题、作者或作品 ID',
        value: state.collected.q
      });
      var comment = h('input', {
        class: 'input', type: 'number', min: '0', max: '50',
        value: overview.comment_pages, style: 'width:76px'
      });
      var exportSelected = h('button', {
        class: 'btn primary', type: 'button', disabled: true
      }, '导出所有勾选');
      var downloadSelected = h('button', {
        class: 'btn', type: 'button', disabled: true
      }, '下载所有勾选');
      var deleteSelected = h('button', {
        class: 'btn danger', type: 'button', disabled: true
      }, '删除所有勾选');
      var clearAll = h('button', {
        class: 'btn danger', type: 'button', disabled: true
      }, '清空全部');
      var mutationBusy = false;
      var maxDelete = 20000;

      var formatBoxes = h('div', { class: 'toolbar', style: 'margin:0' });
      overview.formats.forEach(function (fmt) {
        formatBoxes.appendChild(h('label', { class: 'check' },
          h('input', {
            type: 'checkbox', checked: state.collected.formats.has(fmt),
            onchange: function (event) {
              if (event.target.checked) state.collected.formats.add(fmt);
              else state.collected.formats.delete(fmt);
              updateInfo();
            }
          }), fmt.toUpperCase()));
      });
      formatBoxes.appendChild(h('label', {
        class: 'check', style: 'margin-left:8px'
      }, '微博评论页', comment));

      var grid = h('div', { class: 'grid cols-4 collected-grid' });
      var cols = {};
      var downloadUI = createCollectedDownloadUI(root, overview.download, updateInfo, current);

      function column(key) {
        return state.collected.cols[key];
      }

      function totalSelected() {
        var total = 0;
        Object.keys(cols).forEach(function (key) {
          total += column(key).selected.size;
        });
        return total;
      }

      function allSelectedKeys() {
        var keys = [];
        Object.keys(cols).forEach(function (key) {
          column(key).selected.forEach(function (item) { keys.push(item); });
        });
        return keys;
      }

      function totalItems() {
        return overview.platforms.reduce(function (sum, platform) {
          return sum + Number(platform.total || 0);
        }, 0);
      }

      function updateInfo() {
        var total = totalSelected();
        var noFormats = state.collected.formats.size === 0;
        info.textContent = selectedCountText(total) + ' · 导出格式 '
          + (noFormats ? '未选择'
            : Array.from(state.collected.formats).join(' / '));
        if (total > maxDelete) info.textContent += ' · 删除上限 20,000 条';
        exportSelected.disabled = total === 0 || noFormats || mutationBusy || downloadUI.locked();
        downloadSelected.disabled = total === 0 || mutationBusy || downloadUI.busy();
        deleteSelected.disabled = total === 0 || total > maxDelete || mutationBusy || downloadUI.locked();
        clearAll.disabled = totalItems() === 0 || mutationBusy || downloadUI.locked();
        Object.keys(cols).forEach(updateColumnButtons);
      }

      function updateColumnButtons(key) {
        var col = column(key);
        var count = col.selected.size;
        col.refs.exportBtn.disabled = count === 0
          || state.collected.formats.size === 0 || mutationBusy || downloadUI.locked();
        col.refs.downloadBtn.disabled = count === 0 || mutationBusy || downloadUI.busy();
        col.refs.clearBtn.disabled = !col.total || mutationBusy || downloadUI.locked();
      }

      function drawColumn(key) {
        var col = column(key);
        var data = col.data;
        if (!data) return;
        col.refs.count.textContent = fmtNumber(data.total);
        var host = col.refs.list;
        host.replaceChildren();
        if (!data.items.length) {
          host.appendChild(empty('该栏暂无条目。可在桌面端「采集任务」解析后刷新。'));
        } else {
          data.items.forEach(function (item) {
            var checked = col.selected.has(item.key);
            var kind = item.kind === 'video' ? 'video'
              : (item.kind === 'dynamic' ? 'dynamic' : 'image');
            var checkbox = h('input', { type: 'checkbox', checked: checked });
            var row = h('label', {
              class: 'col-item' + (checked ? ' checked' : '')
            }, checkbox, h('span', { class: 'col-item-main' },
              h('span', { class: 'col-item-title' },
                h('span', { class: 'kind kind-' + kind },
                  '[' + kindLabel(item.kind) + '] '),
                item.url
                  ? h('a', {
                    href: item.url, target: '_blank',
                    rel: 'noopener noreferrer'
                  }, item.title)
                  : item.title),
              h('span', { class: 'col-item-meta' },
                (item.author || '-') + ' · ' + fmtTime(item.publish_time)
                + ' · 播放 ' + fmtNumber(item.play)
                + ' · 赞 ' + fmtNumber(item.like))));
            checkbox.addEventListener('change', function () {
              if (checkbox.checked) col.selected.add(item.key);
              else col.selected.delete(item.key);
              row.classList.toggle('checked', checkbox.checked);
              updateInfo();
            });
            host.appendChild(row);
          });
        }
        drawColumnPager(key);
        updateColumnButtons(key);
      }

      function drawColumnPager(key) {
        var col = column(key);
        var data = col.data;
        if (!data) return;
        col.refs.pager.replaceChildren(
          h('button', {
            class: 'btn ghost mini', type: 'button',
            disabled: data.page <= 1,
            onclick: function () {
              col.page = data.page - 1;
              loadColumn(key);
            }
          }, '上一页'),
          h('span', { class: 'muted small' }, data.page + ' / ' + data.pages),
          h('button', {
            class: 'btn ghost mini', type: 'button',
            disabled: data.page >= data.pages,
            onclick: function () {
              col.page = data.page + 1;
              loadColumn(key);
            }
          }, '下一页'));
      }

      function loadColumn(key) {
        var col = column(key);
        var requestSequence = col.requestSequence = (col.requestSequence || 0) + 1;
        setLoading(col.refs.list, '正在读取条目…');
        api('/api/collected/items?platform=' + encodeURIComponent(key)
          + '&page=' + col.page
          + '&page_size=' + state.collected.pageSize
          + '&q=' + encodeURIComponent(state.collected.q))
          .then(function (data) {
            if (!current() || requestSequence !== col.requestSequence) return;
            col.data = data;
            drawColumn(key);
          }).catch(function (error) {
            if (!current() || requestSequence !== col.requestSequence) return;
            setError(col.refs.list, error, function () { loadColumn(key); });
          });
      }

      function loadAll() {
        Object.keys(cols).forEach(function (key) {
          column(key).page = 1;
          loadColumn(key);
        });
      }

      function columnSelect(key, mode) {
        api('/api/collected/keys?platform=' + encodeURIComponent(key)
          + '&q=' + encodeURIComponent(state.collected.q))
          .then(function (data) {
            if (!current()) return;
            var col = column(key);
            var keys = data.keys || [];
            if (mode === 'all') {
              keys.forEach(function (item) { col.selected.add(item); });
            } else if (mode === 'none') {
              col.selected.clear();
            } else {
              keys.forEach(function (item) {
                if (col.selected.has(item)) col.selected.delete(item);
                else col.selected.add(item);
              });
            }
            if (col.data) drawColumn(key);
            updateInfo();
          }).catch(function (error) {
            if (!current()) return;
            toast('选择失败：' + error.message, 'error');
          });
      }

      function startExport(keys, platform) {
        if (!current() || downloadUI.locked() || mutationBusy) return;
        var formats = Array.from(state.collected.formats);
        if (!formats.length) {
          toast('请至少选择一种导出格式', 'error');
          return;
        }
        if (!keys.length) {
          toast('请先勾选要导出的条目', 'warning');
          return;
        }
        exportSelected.disabled = true;
        downloadSelected.disabled = true;
        post('/api/collected/export', {
          keys: keys, platform: platform || '', keyword: '',
          formats: formats, comment_pages: Number(comment.value || 0)
        }).then(function (data) {
          if (!current()) return;
          watchJob(jobHost, data.job, function () {
            if (!current()) return;
            toast('导出完成', 'success');
            updateInfo();
            loadAll();
          });
        }).catch(function (error) {
          if (!current()) return;
          updateInfo();
          toast(error.message, 'error');
        });
      }

      function startDownload(keys) { downloadUI.start(keys); }

      function submitMutation(path, payload, successLabel) {
        if (mutationBusy) return;
        mutationBusy = true;
        updateInfo();
        payload.confirmed = true;
        post(path, payload).then(function (data) {
          if (!current()) return;
          mutationBusy = false;
          Object.keys(state.collected.cols).forEach(function (key) {
            var col = state.collected.cols[key];
            col.selected.clear();
            col.page = 1;
          });
          var deleted = Number(data.deleted || 0);
          if (deleted) toast(successLabel(deleted), 'success');
          else toast('采集结果已变化，列表已刷新', 'info');
          renderCollected(root);
        }).catch(function (error) {
          if (!current()) return;
          mutationBusy = false;
          if (!current()) return;
          updateInfo();
          toast(error.message, 'error');
        });
      }

      function removeSelected() {
        var keys = allSelectedKeys();
        if (!keys.length || keys.length > maxDelete || mutationBusy) return;
        if (!window.confirm('删除已勾选的 ' + fmtNumber(keys.length)
            + ' 条采集记录？\n\n只删除本地采集记录，不会删除已下载的本地文件。'
            + '\n\n此操作不可撤销。')) return;
        submitMutation('/api/collected/delete', { keys: keys }, function (count) {
          return '已删除 ' + fmtNumber(count) + ' 条采集记录';
        });
      }

      function clearPlatform(platform) {
        var target = overview.platforms.find(function (item) {
          return item.key === platform;
        });
        var count = target ? Number(target.total || 0) : 0;
        if (!count || mutationBusy) return;
        if (!window.confirm('清空「' + target.name + '」栏的 '
            + fmtNumber(count) + ' 条采集记录？\n\n只删除本地采集记录，不会删除已下载的本地文件。'
            + '\n\n此操作不可撤销。')) return;
        submitMutation('/api/collected/clear', { platform: platform }, function (deleted) {
          return '已清空「' + target.name + '」栏 ' + fmtNumber(deleted) + ' 条采集记录';
        });
      }

      function clearEverything() {
        var count = totalItems();
        if (!count || mutationBusy) return;
        if (!window.confirm('清空全部 ' + fmtNumber(count)
            + ' 条采集记录？\n\n只删除本地采集记录，不会删除已下载的本地文件。'
            + '\n\n此操作不可撤销。')) return;
        submitMutation('/api/collected/clear', { platform: 'all' }, function (deleted) {
          return '已清空全部 ' + fmtNumber(deleted) + ' 条采集记录';
        });
      }

      overview.platforms.forEach(function (platform) {
        var col = state.collected.cols[platform.key];
        if (!col) {
          col = state.collected.cols[platform.key] = {
            page: 1, data: null, selected: new Set()
          };
        }
        cols[platform.key] = col;
        var listHost = h('div', { class: 'col-list' });
        var pagerHost = h('div', { class: 'col-pager' });
        var exportBtn = h('button', {
          class: 'btn mini', type: 'button', disabled: true
        }, '导出');
        var downloadBtn = h('button', {
          class: 'btn mini', type: 'button', disabled: true
        }, '下载');
        var clearBtn = h('button', {
          class: 'btn danger mini', type: 'button',
          disabled: Number(platform.total || 0) === 0
        }, '清空');
        clearBtn.addEventListener('click', function () {
          clearPlatform(platform.key);
        });
        var selectAll = h('button', {
          class: 'btn ghost mini', type: 'button',
          onclick: function () { columnSelect(platform.key, 'all'); }
        }, '全选');
        var invert = h('button', {
          class: 'btn ghost mini', type: 'button',
          onclick: function () { columnSelect(platform.key, 'invert'); }
        }, '反选');
        var selectNone = h('button', {
          class: 'btn ghost mini', type: 'button',
          onclick: function () { columnSelect(platform.key, 'none'); }
        }, '全不选');
        exportBtn.addEventListener('click', function () {
          startExport(Array.from(col.selected), platform.key);
        });
        downloadBtn.addEventListener('click', function () {
          startDownload(Array.from(col.selected));
        });
        col.total = Number(platform.total || 0);
        col.refs = {
          count: h('span', { class: 'muted small' }, fmtNumber(platform.total)),
          list: listHost, pager: pagerHost,
          exportBtn: exportBtn, downloadBtn: downloadBtn, clearBtn: clearBtn
        };
        grid.appendChild(h('div', { class: 'card platform-col' },
          h('div', { class: 'col-head' },
            h('span', { class: 'row-title' }, platform.name),
            col.refs.count),
          h('div', { class: 'col-tools' }, selectAll, invert, selectNone),
          h('div', { class: 'col-tools' }, exportBtn, downloadBtn, clearBtn),
          listHost,
          pagerHost));
      });

      exportSelected.addEventListener('click', function () {
        startExport(allSelectedKeys(), '');
      });
      downloadSelected.addEventListener('click', function () {
        startDownload(allSelectedKeys());
      });
      deleteSelected.addEventListener('click', removeSelected);
      clearAll.addEventListener('click', clearEverything);

      search.addEventListener('input', function () {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(function () {
          if (!current()) return;
          state.collected.q = search.value.trim();
          loadAll();
          updateInfo();
        }, 320);
      });

      root.replaceChildren(
        h('div', { class: 'card', style: 'margin-bottom:12px' },
          h('div', { class: 'toolbar' },
            exportSelected, downloadSelected, deleteSelected, clearAll,
            h('span', { class: 'spacer' }), info),
          h('div', { class: 'toolbar', style: 'margin-top:8px' },
            search, formatBoxes),
          h('div', { style: 'margin-top:8px' }, downloadUI.controls)),
        grid,
        jobHost, downloadUI.host);
      updateInfo();
      loadAll();
      downloadUI.restore();
    }).catch(function (error) {
      if (!current()) return;
      setError(root, error, function () { renderCollected(root); });
    });
  }

  function renderNetdisk(root) {
    setLoading(root, '正在读取网盘备份状态…');
    api('/api/netdisk').then(function (data) {
      root.replaceChildren();
      var tabs = h('div', { class: 'tabs' });
      var host = h('div');
      var providers = data.providers || [];
      var providerLabel = {};
      providers.forEach(function (item) { providerLabel[item.value] = item.label; });
      var TABS = [['backup', '网盘备份'], ['download', '网盘下载']];
      TABS.forEach(function (item) {
        tabs.appendChild(h('button', {
          class: 'tab' + (state.netdisk.tab === item[0] ? ' active' : ''),
          type: 'button',
          onclick: function () {
            state.netdisk.tab = item[0];
            tabs.querySelectorAll('.tab').forEach(function (button, index) {
              button.classList.toggle('active', TABS[index][0] === item[0]);
            });
            renderTab();
          }
        }, item[1]));
      });
      root.appendChild(tabs);
      root.appendChild(host);

      function renderTab() {
        host.replaceChildren();
        if (state.netdisk.tab === 'backup') renderBackup();
        else renderDownload();
      }

      function editMapping(mapping) {
        var form = {
          id: mapping ? mapping.id : '',
          provider: h('select', { class: 'select' },
            providers.map(function (item) {
              return h('option', {
                value: item.value,
                selected: mapping
                  ? item.value === mapping.provider
                  : item.value === 'quark'
              }, item.label);
            })),
          local: h('input', {
            class: 'input', style: 'width:100%',
            placeholder: '本地目录完整路径，如 D:\\WindowsDocs\\视频',
            value: mapping ? mapping.local_dir : ''
          }),
          remote: h('input', {
            class: 'input', style: 'width:100%',
            placeholder: '云端目录，如 封茗囧菌直播录屏2017年起',
            value: mapping ? mapping.remote_dir : ''
          }),
          exclude: h('input', {
            class: 'input', style: 'width:100%',
            placeholder: '排除规则，分号分隔，如 cache/*; *.tmp',
            value: mapping ? mapping.exclude : ''
          }),
          maxMb: h('input', {
            class: 'input', style: 'width:110px', type: 'number', min: '0',
            value: String(mapping ? mapping.max_file_mb : 0)
          }),
          enabled: h('input', {
            type: 'checkbox', checked: mapping ? !!mapping.enabled : true
          }),
          replace: h('input', {
            type: 'checkbox',
            checked: mapping ? mapping.replace_changed !== false : true
          }),
          share: h('input', {
            type: 'checkbox', checked: mapping ? !!mapping.share : false
          }),
          expire: h('select', { class: 'select' },
            ['永久', '7天', '30天', '1天'].map(function (value) {
              return h('option', {
                value: value,
                selected: mapping ? mapping.share_expire === value : value === '永久'
              }, value);
            })),
          passcode: h('input', {
            type: 'checkbox', checked: mapping ? !!mapping.share_passcode : false
          })
        };
        var errLine = h('div', { class: 'muted small', style: 'color:var(--danger)' });
        var overlay = h('div', { class: 'preview-overlay' });
        overlay.addEventListener('click', function (event) {
          if (event.target === overlay) overlay.remove();
        });
        var saveBtn = h('button', { class: 'btn primary', type: 'button' },
          mapping ? '保存修改' : '新增映射');
        overlay.appendChild(h('div', {
          class: 'preview-box', style: 'max-width:640px'
        },
          h('div', { class: 'preview-caption' },
            h('span', null, mapping ? '编辑备份映射' : '新增备份映射'),
            h('button', {
              class: 'btn', type: 'button',
              onclick: function () { overlay.remove(); }
            }, '取消')),
          h('div', { style: 'padding:12px 14px' },
            h('div', { class: 'kv' }, h('span', { class: 'muted' }, '网盘'),
              form.provider),
            h('div', { class: 'kv', style: 'margin-top:8px' },
              h('span', { class: 'muted' }, '本地目录'), form.local),
            h('div', { class: 'kv', style: 'margin-top:8px' },
              h('span', { class: 'muted' }, '云端目录'), form.remote),
            h('div', { class: 'kv', style: 'margin-top:8px' },
              h('span', { class: 'muted' }, '排除规则'), form.exclude),
            h('div', { class: 'toolbar', style: 'margin-top:8px' },
              h('span', { class: 'muted small' }, '单文件上限 MB'),
              form.maxMb,
              h('label', { class: 'muted small' }, form.enabled, ' 启用'),
              h('label', { class: 'muted small' }, form.replace, ' 替换已变更文件'),
              h('label', { class: 'muted small' }, form.share, ' 完成后生成分享'),
              form.expire,
              h('label', { class: 'muted small' }, form.passcode, ' 提取码')),
            errLine,
            h('div', { class: 'toolbar', style: 'margin-top:10px' },
              h('span', { class: 'muted small' },
                '本地目录必须已存在；保存后立即生效，下一次备份按新规则执行。'),
              h('span', { style: 'flex:1' }), saveBtn))));
        document.body.appendChild(overlay);
        saveBtn.addEventListener('click', function () {
          saveBtn.disabled = true;
          post('/api/netdisk/mappings', {
            id: form.id,
            provider: form.provider.value,
            local_dir: form.local.value.trim(),
            remote_dir: form.remote.value.trim(),
            exclude: form.exclude.value.trim(),
            max_file_mb: Number(form.maxMb.value) || 0,
            enabled: form.enabled.checked,
            replace_changed: form.replace.checked,
            share: form.share.checked,
            share_expire: form.expire.value,
            share_passcode: form.passcode.checked
          }).then(function (result) {
            toast(result.summary || '已保存', 'success');
            overlay.remove();
            renderNetdisk(root);
          }).catch(function (error) {
            saveBtn.disabled = false;
            errLine.textContent = '保存失败：' + error.message;
          });
        });
      }

      function renderBackup() {
        var mappings = data.mappings || [];
        var schedule = data.schedule || {};
        var files = mappings.reduce(function (sum, item) {
          return sum + (item.files || 0);
        }, 0);
        var bytes = mappings.reduce(function (sum, item) {
          return sum + (item.bytes || 0);
        }, 0);
        var schedText = schedule.mode === 'interval'
          ? ('每 ' + (schedule.interval_minutes || 120) + ' 分钟')
          : ('每日 ' + (schedule.time || '02:30'));
        var jobHost = h('div');
        var running = false;
        var addBtn = h('button', { class: 'btn', type: 'button' }, '新增映射');
        var backupBtn = h('button', {
          class: 'btn primary', type: 'button'
        }, '立即备份');
        addBtn.addEventListener('click', function () { editMapping(null); });
        backupBtn.addEventListener('click', function () {
          if (running) return;
          var enabled = mappings.filter(function (item) {
            return item.enabled && item.local_dir;
          });
          if (!enabled.length) {
            toast('没有启用的备份目录，请先新增或启用一条映射', 'warning');
            return;
          }
          if (!window.confirm('立即备份\n\n将按顺序备份 ' + enabled.length
            + ' 组启用的映射；已有且未变化的文件自动跳过，'
            + '上传完成后回写每组最近运行结果。\n\n确认开始？')) {
            return;
          }
          running = true;
          backupBtn.disabled = true;
          addBtn.disabled = true;
          post('/api/netdisk/backup', {}).then(function (result) {
            watchJob(jobHost, result.job, function (job) {
              running = false;
              backupBtn.disabled = false;
              addBtn.disabled = false;
              var outcome = job.result || {};
              toast(outcome.summary || '备份完成',
                outcome.failed ? 'warning' : 'success');
              var shareHost = h('div');
              (outcome.shares || []).forEach(function (item) {
                shareHost.appendChild(h('div', { class: 'muted small' },
                  '分享：' + item.url
                  + (item.passcode ? '  提取码：' + item.passcode : '')));
              });
              if ((outcome.shares || []).length) {
                jobHost.appendChild(h('div', { class: 'card' },
                  h('div', { class: 'row-title' }, '本次分享链接'),
                  shareHost));
              }
              setTimeout(function () { renderNetdisk(root); }, 1200);
            }, {
              cancelable: true,
              onSettled: function (job) {
                running = false;
                backupBtn.disabled = false;
                addBtn.disabled = false;
                if (job.status === 'error') {
                  toast('备份失败：' + (job.error || '未知错误'), 'error');
                }
              }
            });
          }).catch(function (error) {
            running = false;
            backupBtn.disabled = false;
            addBtn.disabled = false;
            toast('备份失败：' + error.message, 'error');
          });
        });

        host.appendChild(h('div', {
          class: 'muted small', style: 'margin-bottom:8px'
        }, '共 ' + mappings.length + ' 组映射 · 定时 ' + schedText
          + ' · 已备份 ' + fmtNumber(files) + ' 个文件 · ' + fmtBytes(bytes)));
        host.appendChild(h('div', { class: 'toolbar', style: 'margin-bottom:8px' },
          addBtn, backupBtn,
          h('span', { class: 'muted small' },
            '立即备份与桌面端同一引擎。')));
        host.appendChild(jobHost);
        if (!mappings.length) {
          host.appendChild(empty(
            '还没有备份目录。点「新增映射」选择本地目录与云端目录。'));
        }
        mappings.forEach(function (mapping) {
          var extras = [];
          if (mapping.exclude) extras.push('排除：' + mapping.exclude);
          if (mapping.max_file_mb) {
            extras.push('单文件上限 ' + mapping.max_file_mb + 'MB');
          }
          if (mapping.share) {
            extras.push('生成分享链接'
              + (mapping.last_share_url
                ? '：' + mapping.last_share_url : ''));
          }
          var editBtn = h('button', { class: 'btn', type: 'button' }, '编辑');
          editBtn.addEventListener('click', function () { editMapping(mapping); });
          var toggleBtn = h('button', { class: 'btn', type: 'button' },
            mapping.enabled ? '停用' : '启用');
          toggleBtn.addEventListener('click', function () {
            toggleBtn.disabled = true;
            post('/api/netdisk/mappings/enabled', {
              id: mapping.id, enabled: !mapping.enabled
            }).then(function (result) {
              toast(result.summary || '已保存', 'success');
              renderNetdisk(root);
            }).catch(function (error) {
              toggleBtn.disabled = false;
              toast('操作失败：' + error.message, 'error');
            });
          });
          var delBtn = h('button', {
            class: 'btn danger', type: 'button'
          }, '删除');
          delBtn.addEventListener('click', function () {
            if (!window.confirm('删除备份映射\n\n将删除「'
              + (mapping.local_dir || '') + ' → ' + (mapping.remote_dir || '')
              + '」这条映射。\n只删除映射配置，不会删除本地文件或云端文件。\n\n确认删除？')) {
              return;
            }
            delBtn.disabled = true;
            post('/api/netdisk/mappings/delete', {
              id: mapping.id, confirmed: true
            }).then(function (result) {
              toast(result.summary || '已删除', 'success');
              renderNetdisk(root);
            }).catch(function (error) {
              delBtn.disabled = false;
              toast('删除失败：' + error.message, 'error');
            });
          });
          host.appendChild(h('div', {
            class: 'card', style: 'margin-bottom:12px'
          },
            h('div', { class: 'toolbar' },
              h('span', { class: 'badge' }, mapping.provider_name),
              h('span', {
                class: 'row-title',
                style: 'white-space:normal;overflow-wrap:anywhere',
                title: mapping.local_dir + ' → ' + mapping.remote_dir
              }, (mapping.local_dir || '（未选本地目录）') + ' → '
                + (mapping.remote_dir || '（未设云端目录）')),
              h('span', { class: 'badge ' + (mapping.enabled ? 'ok' : '') },
                mapping.enabled ? '启用' : '停用'),
              h('span', { style: 'flex:1' }),
              editBtn, toggleBtn, delBtn),
            h('div', { class: 'muted small', style: 'margin-top:4px' },
              '已备份 ' + fmtNumber(mapping.files) + ' 个 · '
              + fmtBytes(mapping.bytes)
              + (mapping.last_run
                ? ' · 最近 ' + mapping.last_run
                  + (mapping.last_result ? ' · ' + mapping.last_result : '')
                : ' · 尚未运行')),
            extras.length ? h('div', {
              class: 'muted small', style: 'margin-top:4px'
            }, extras.join(' ｜ ')) : null));
        });

        var runs = data.runs || [];
        var runsCard = h('div', {
          class: 'card', style: 'margin-bottom:12px'
        }, h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '最近运行'));
        if (!runs.length) {
          runsCard.appendChild(empty('暂无运行记录。'));
        } else {
          var head = h('tr');
          ['完成时间', '本地目录', '扫描', '上传', '跳过', '失败', '大小', '状态']
            .forEach(function (title, index) {
              head.appendChild(h('th', {
                class: index >= 2 && index <= 6 ? 'num' : ''
              }, title));
            });
          var body = h('tbody');
          runs.forEach(function (row) {
            body.appendChild(h('tr', null,
              h('td', null, row.finished_at || '-'),
              h('td', { class: 'ellipsis' }, row.local_dir || '-'),
              h('td', { class: 'num' }, fmtNumber(row.scanned)),
              h('td', { class: 'num' }, fmtNumber(row.uploaded)),
              h('td', { class: 'num' }, fmtNumber(row.skipped)),
              h('td', { class: 'num' }, fmtNumber(row.failed)),
              h('td', { class: 'num' }, fmtBytes(row.bytes)),
              h('td', null, h('span', {
                class: 'badge ' + (row.ok ? 'ok' : 'warn')
              }, row.ok ? '成功' : '有失败'))));
          });
          runsCard.appendChild(h('div', { class: 'table-wrap' },
            h('table', { class: 'db-table' },
              h('thead', null, head), body)));
        }
        host.appendChild(runsCard);

        var log = data.log || [];
        host.appendChild(h('div', { class: 'card' },
          h('div', { class: 'row-title', style: 'margin-bottom:8px' },
            '任务日志（config/quark_backup_task.log）'),
          log.length
            ? h('pre', { class: 'log-box' }, log.join('\n'))
            : empty('暂无任务日志。')));
      }

      function renderDownload() {
        var rootId = (data.root_ids || {})[providers.length ? providers[0].value : 'quark'] || '0';
        var providerSel = h('select', { class: 'select' },
          providers.map(function (item) {
            return h('option', { value: item.value }, item.label);
          }));
        var crumbs = [{ fid: (data.root_ids || {})[providerSel.value] || rootId,
                        name: '根目录' }];
        var selected = new Map();
        var listHost = h('div');
        var listJobHost = h('div');
        var dlJobHost = h('div');
        var pathLabel = h('span', { class: 'muted small' });
        var saveInput = h('input', {
          class: 'input grow', value: data.default_save_dir || '',
          placeholder: '保存到（导出目录或工作目录内）'
        });
        var extractCb = h('input', { type: 'checkbox' });
        var extractOption = h('label', {
          class: 'muted small',
          title: '成功下载的新压缩包用内置 7-Zip 解压到同名文件夹；已跳过或加密的压缩包不解压。',
          style: 'display:flex;align-items:center;gap:6px;white-space:nowrap'
        }, extractCb, '下载后自动解压');
        var upBtn = h('button', { class: 'btn', type: 'button' }, '上一级');
        var refreshBtn = h('button', { class: 'btn', type: 'button' }, '刷新');
        var dlBtn = h('button', {
          class: 'btn primary', type: 'button', disabled: true
        }, '下载选中');
        var folderBtn = h('button', {
          class: 'btn', type: 'button'
        }, '下载当前文件夹');
        var selLabel = h('span', { class: 'muted small' }, '');
        var busy = false;

        function currentFid() { return crumbs[crumbs.length - 1].fid; }

        function syncPath() {
          pathLabel.textContent = ' / ' + crumbs.map(function (item) {
            return item.name;
          }).join(' / ');
          upBtn.disabled = busy || crumbs.length <= 1;
          dlBtn.disabled = busy || selected.size === 0;
          dlBtn.textContent = busy ? '处理中…' : '下载选中';
          folderBtn.disabled = busy;
          selLabel.textContent = selected.size
            ? '已选 ' + selected.size + ' 个文件' : '';
        }

        function enter(fid, name) {
          crumbs.push({ fid: fid, name: name });
          selected.clear();
          loadDir();
        }

        function loadDir() {
          busy = true;
          syncPath();
          setLoading(listHost, '正在读取云端目录…');
          post('/api/netdisk/cloud/list', {
            provider: providerSel.value, fid: currentFid()
          }).then(function (result) {
            watchJob(listJobHost, result.job, function (job) {
              busy = false;
              syncPath();
              var outcome = job.result || {};
              var entries = outcome.entries || [];
              if (!entries.length) {
                listHost.replaceChildren(empty('该目录为空。'));
                return;
              }
              var head = h('tr', null,
                h('th', { style: 'width:32px' }, ''),
                h('th', null, '名称'), h('th', null, '类型'),
                h('th', { class: 'num' }, '大小'),
                h('th', null, '修改时间'));
              var body = h('tbody');
              entries.forEach(function (entry) {
                var check = h('input', { type: 'checkbox' });
                if (!entry.dir) {
                  check.addEventListener('change', function () {
                    if (check.checked) selected.set(entry.fid, entry);
                    else selected.delete(entry.fid);
                    syncPath();
                  });
                } else {
                  check.disabled = true;
                }
                var nameNode = entry.dir
                  ? h('a', {
                    href: '#', title: '进入文件夹', onclick: function (event) {
                      event.preventDefault();
                      enter(entry.fid, entry.name);
                    }
                  }, entry.name + '/')
                  : h('span', null, entry.name);
                body.appendChild(h('tr', null,
                  h('td', null, check),
                  h('td', { class: 'ellipsis' }, nameNode),
                  h('td', { class: 'muted small' },
                    entry.dir ? '文件夹' : '文件'),
                  h('td', { class: 'num' },
                    entry.dir ? '-' : fmtBytes(entry.size)),
                  h('td', { class: 'muted small' }, entry.updated || '-')));
              });
              var parts = [];
              if (outcome.truncated) {
                parts.push(h('div', {
                  class: 'muted small', style: 'margin:6px 2px'
                }, '目录超过 ' + fmtNumber(outcome.total)
                  + ' 项，仅显示已加载部分。'));
              }
              parts.push(h('div', { class: 'table-wrap' },
                h('table', { class: 'db-table' },
                  h('thead', null, head), body)));
              listHost.replaceChildren.apply(listHost, parts);
            }, {
              onSettled: function (job) {
                busy = false;
                syncPath();
                if (job.status === 'error') {
                  setError(listHost, new Error(job.error || '列目录失败'),
                    loadDir);
                }
              }
            });
          }).catch(function (error) {
            busy = false;
            syncPath();
            setError(listHost, error, loadDir);
          });
        }

        function doDownload(payload, title) {
          if (busy) return;
          var extractNote = extractCb.checked
            ? '\n\n成功下载的压缩包将用内置 7-Zip 解压到同名文件夹；同名文件可能被覆盖。' : '';
          if (!window.confirm(title + '\n\n保存到：' + saveInput.value.trim()
            + '\n\n已存在的同名同大小文件会跳过；中断后可重新下载续传。'
            + extractNote + '\n\n确认下载？')) {
            return;
          }
          busy = true;
          syncPath();
          payload.provider = providerSel.value;
          payload.save_dir = saveInput.value.trim();
          payload.auto_extract = extractCb.checked;
          post('/api/netdisk/cloud/download', payload).then(function (result) {
            watchJob(dlJobHost, result.job, function (job) {
              busy = false;
              syncPath();
              var outcome = job.result || {};
              var hasFailures = !!(outcome.failed || outcome.extract_failed
                || outcome.extract_tool_unavailable || outcome.cancelled);
              toast(outcome.summary || '下载完成',
                hasFailures ? 'warning' : 'success');
              var failureLines = [];
              if (outcome.failures && outcome.failures.length) {
                failureLines.push('下载失败：' + outcome.failures.map(function (item) {
                  return item.name + '（' + (item.error || '原因未提供') + '）';
                }).join('；'));
              }
              if (outcome.extract_failures && outcome.extract_failures.length) {
                failureLines.push('解压失败：' + outcome.extract_failures.map(function (item) {
                  return item.name + '（' + (item.error || '原因未提供') + '）';
                }).join('；'));
              }
              if (failureLines.length) {
                dlJobHost.appendChild(h('div', {
                  class: 'card', style: 'margin-top:8px'
                }, h('div', { class: 'muted small' },
                  failureLines.join('；'))));
              }
            }, {
              cancelable: true,
              onSettled: function (job) {
                busy = false;
                syncPath();
                if (job.status === 'error') {
                  toast('下载失败：' + (job.error || '未知错误'), 'error');
                }
              }
            });
          }).catch(function (error) {
            busy = false;
            syncPath();
            toast('下载失败：' + error.message, 'error');
          });
        }

        upBtn.addEventListener('click', function () {
          if (crumbs.length > 1) {
            crumbs.pop();
            selected.clear();
            loadDir();
          }
        });
        refreshBtn.addEventListener('click', function () {
          selected.clear();
          loadDir();
        });
        providerSel.addEventListener('change', function () {
          crumbs = [{ fid: (data.root_ids || {})[providerSel.value] || '0',
                      name: '根目录' }];
          selected.clear();
          loadDir();
        });
        dlBtn.addEventListener('click', function () {
          var files = Array.from(selected.values()).map(function (entry) {
            return { fid: entry.fid, name: entry.name, size: entry.size,
                     download_id: entry.download_id };
          });
          if (!files.length) return;
          doDownload({ files: files, folders: [] },
            '下载选中 ' + files.length + ' 个文件');
        });
        folderBtn.addEventListener('click', function () {
          var folder = crumbs[crumbs.length - 1];
          doDownload({ files: [], folders: [
            { fid: folder.fid, name: folder.name }
          ] }, '下载文件夹：' + folder.name);
        });

        host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
          h('div', { class: 'toolbar' },
            h('span', { class: 'muted small' }, '网盘'), providerSel,
            upBtn, refreshBtn, pathLabel,
            h('span', { style: 'flex:1' }), selLabel, dlBtn, folderBtn),
          h('div', { class: 'toolbar', style: 'margin-top:8px' },
            h('span', { class: 'muted small' }, '保存到'), saveInput,
            extractOption),
          h('div', { class: 'muted small', style: 'margin-top:6px' },
            '浏览云端目录并下载到导出目录或工作目录内；文件夹会递归下载并保留层级，'
            + '已存在的同名同大小文件自动跳过。')));
        host.appendChild(listJobHost);
        host.appendChild(dlJobHost);
        host.appendChild(listHost);
        loadDir();
      }

      renderTab();
    }).catch(function (error) {
      setError(root, error, function () { renderNetdisk(root); });
    });
  }

  function renderRenameBatch(root) {
    var batchState = state.rename_batch;
    var page = h('div', { 'data-rename-batch-page': 'true', style: 'min-width:0;max-width:100%' });
    root.replaceChildren(page);
    root = page;
    function current() { return page.isConnected; }
    setLoading(root, '正在读取改名设置…');
    api('/api/rename-batch').then(function (data) {
      if (!current()) return;
      root.replaceChildren();
      if (!state.rename_batch.path) state.rename_batch.path = data.work_dir || '';
      var pathInput = h('input', {
        class: 'input grow',
        placeholder: '要扫描的文件夹完整路径',
        value: state.rename_batch.path || ''
      });
      var recursiveCb = h('input', {
        type: 'checkbox', checked: !!state.rename_batch.recursive
      });
      var dirRenameCb = h('input', {
        type: 'checkbox', checked: !!state.rename_batch.dirRename
      });
      var filterSel = h('select', { class: 'select' });
      (data.filters || []).forEach(function (item) {
        filterSel.appendChild(h('option', {
          value: item.key,
          selected: item.key === state.rename_batch.filter
        }, item.name));
      });
      var scanBtn = h('button', {
        class: 'btn primary', type: 'button'
      }, '扫描预览');
      var template = h('input', {
        class: 'input', placeholder: '如 {名}_{序号}，留空不启用'
      });
      var prefix = h('input', {
        class: 'input', placeholder: '前缀', style: 'width:120px'
      });
      var suffix = h('input', {
        class: 'input', placeholder: '后缀', style: 'width:120px'
      });
      var find = h('input', {
        class: 'input', placeholder: '查找', style: 'width:120px'
      });
      var replaceTo = h('input', {
        class: 'input', placeholder: '替换为', style: 'width:120px'
      });
      var caseSel = h('select', { class: 'select' });
      [['', '大小写不变'], ['upper', '全部大写'], ['lower', '全部小写'],
        ['capital', '首字母大写']].forEach(function (pair) {
        caseSel.appendChild(h('option', { value: pair[0] }, pair[1]));
      });
      var convertSel = h('select', { class: 'select' });
      [['', '全半角不变'], ['full2half', '全角转半角'],
        ['half2full', '半角转全角']].forEach(function (pair) {
        convertSel.appendChild(h('option', { value: pair[0] }, pair[1]));
      });
      var extCaseSel = h('select', { class: 'select' });
      [['', '扩展名不变'], ['upper', '扩展名大写'], ['lower', '扩展名小写'],
        ['delete', '删除扩展名']].forEach(function (pair) {
        extCaseSel.appendChild(h('option', { value: pair[0] }, pair[1]));
      });
      var newExt = h('input', {
        class: 'input', placeholder: '如 png（留空不改）', style: 'width:120px'
      });
      var kwInput = h('input', {
        class: 'input', placeholder: '定位关键词', style: 'width:120px'
      });
      var kwText = h('input', {
        class: 'input', placeholder: '插入文本', style: 'width:120px'
      });
      var kwAfterCb = h('input', { type: 'checkbox', checked: true });
      var posText = h('input', {
        class: 'input', placeholder: '插入文本', style: 'width:120px'
      });
      var posIdx = h('input', {
        class: 'input', type: 'number', value: '0', min: '0',
        style: 'width:72px'
      });
      var fromRightCb = h('input', { type: 'checkbox' });
      var textmode = h('textarea', {
        class: 'textarea',
        rows: 4,
        placeholder: '每行一个完整新文件名（含扩展名）；行顺序与预览一致，'
          + '留空表示沿用上面的规则结果'
      });
      var numberingCb = h('input', { type: 'checkbox' });
      var randomCb = h('input', { type: 'checkbox' });
      var startInput = h('input', {
        class: 'input', type: 'number', value: '1', style: 'width:72px'
      });
      var widthInput = h('input', {
        class: 'input', type: 'number', value: '2', style: 'width:72px'
      });
      var ignoreExtCb = h('input', { type: 'checkbox', checked: true });
      var conflictCb = h('input', { type: 'checkbox', checked: true });
      var regexCb = h('input', { type: 'checkbox' });
      var replaceAllCb = h('input', { type: 'checkbox', checked: true });
      var replaceCaseCb = h('input', { type: 'checkbox' });
      var numModeSel = h('select', { class: 'select' },
        h('option', { value: 'suffix' }, '加在末尾'), h('option', { value: 'prefix' }, '加在开头'));
      var stepInput = h('input', { class: 'input', type: 'number', value: '1', min: '1', max: '1000000', style: 'width:96px' });
      var delTypeBoxes = {};
      var delTypeRow = h('div', { class: 'toolbar' });
      [['space', '空格'], ['digit', '数字'], ['lower', '小写'],
        ['upper', '大写'], ['chinese', '中文'], ['special', '特殊字符']
      ].forEach(function (pair) {
        var box = h('input', { type: 'checkbox' });
        delTypeBoxes[pair[0]] = box;
        delTypeRow.appendChild(h('label', { class: 'check' }, box,
          ' ' + pair[1]));
      });
      var delPos = h('input', {
        class: 'input', type: 'number', value: '0', min: '0',
        style: 'width:72px'
      });
      var delCnt = h('input', {
        class: 'input', type: 'number', value: '0', min: '0',
        style: 'width:72px'
      });
      var delRight = h('input', { type: 'checkbox' });
      var delKw = h('input', {
        class: 'input', type: 'text', placeholder: '定位关键词',
        style: 'min-width:120px'
      });
      var delKwCnt = h('input', {
        class: 'input', type: 'number', value: '0', min: '0',
        style: 'width:72px'
      });
      var delDir = h('select', { class: 'select' },
        h('option', { value: 'right' }, '向右删'),
        h('option', { value: 'left' }, '向左删'));
      var delIncl = h('input', { type: 'checkbox' });
      var delPosRow = h('div', { class: 'toolbar' },
        h('span', { class: 'muted small' }, '从第'), delPos,
        h('span', { class: 'muted small' }, '个字符起删除'), delCnt,
        h('span', { class: 'muted small' }, '个字符'),
        h('label', { class: 'check' }, delRight, ' 从右往左'),
        h('span', { class: 'muted small' }, '（数量 0 表示不按位置删）'));
      var delKwRow = h('div', { class: 'toolbar' },
        h('span', { class: 'muted small' }, '关键词'), delKw, delDir,
        delKwCnt, h('span', { class: 'muted small' }, '个字符'),
        h('label', { class: 'check' }, delIncl, ' 包含关键词本身'));
      function collect() {
        return {
          path: pathInput.value.trim(),
          recursive: recursiveCb.checked,
          filter: filterSel.value,
          dir_rename: dirRenameCb.checked,
          template: template.value.trim(),
          prefix: prefix.value,
          suffix: suffix.value,
          find: find.value,
          to: replaceTo.value,
          regex: regexCb.checked,
          replace_all: replaceAllCb.checked,
          replace_case: replaceCaseCb.checked,
          case: caseSel.value,
          convert: convertSel.value,
          ext_case: extCaseSel.value,
          new_ext: newExt.value,
          kw: kwInput.value,
          kw_text: kwText.value,
          kw_after: kwAfterCb.checked,
          pos_idx: posIdx.value,
          pos_text: posText.value,
          from_right: fromRightCb.checked,
          del_types: Object.keys(delTypeBoxes).filter(function (key) {
            return delTypeBoxes[key].checked;
          }),
          del_pos: delPos.value,
          del_cnt: delCnt.value,
          del_from_right: delRight.checked,
          del_kw: delKw.value,
          del_kw_cnt: delKwCnt.value,
          del_dir: delDir.value,
          del_incl: delIncl.checked,
          textmode: textmode.value,
          numbering: numberingCb.checked,
          num_mode: numModeSel.value,
          step: stepInput.value,
          random: randomCb.checked,
          start: startInput.value,
          width: widthInput.value,
          ignore_ext: ignoreExtCb.checked,
          conflict: conflictCb.checked
        };
      }
      var controls = {
        path: pathInput, recursive: recursiveCb, filter: filterSel, dir_rename: dirRenameCb,
        template: template, prefix: prefix, suffix: suffix, find: find, to: replaceTo,
        regex: regexCb, replace_all: replaceAllCb, replace_case: replaceCaseCb,
        case: caseSel, convert: convertSel, ext_case: extCaseSel, new_ext: newExt,
        kw: kwInput, kw_text: kwText, kw_after: kwAfterCb, pos_idx: posIdx, pos_text: posText,
        from_right: fromRightCb, del_pos: delPos, del_cnt: delCnt, del_from_right: delRight,
        del_kw: delKw, del_kw_cnt: delKwCnt, del_dir: delDir, del_incl: delIncl,
        textmode: textmode, numbering: numberingCb, num_mode: numModeSel, step: stepInput,
        random: randomCb, start: startInput, width: widthInput, ignore_ext: ignoreExtCb, conflict: conflictCb
      };
      var names = { path: '文件夹', recursive: '包含子文件夹', filter: '文件类型', dir_rename: '文件夹改名',
        template: '命名模板', prefix: '前缀', suffix: '后缀', find: '查找内容', to: '替换内容',
        regex: '正则表达式', replace_all: '替换全部', replace_case: '区分大小写', case: '大小写规则',
        convert: '全半角规则', ext_case: '扩展名规则', new_ext: '新扩展名', kw: '插入定位关键词',
        kw_text: '关键词插入文本', kw_after: '在关键词后插入', pos_idx: '插入位置', pos_text: '位置插入文本',
        from_right: '插入位置从右往左', del_pos: '删除起始位置', del_cnt: '删除字符数量',
        del_from_right: '删除位置从右往左', del_kw: '删除定位关键词', del_kw_cnt: '关键词删除字符数量',
        del_dir: '关键词删除方向', del_incl: '删除包含关键词', textmode: '逐行命名内容', numbering: '添加序号',
        num_mode: '序号位置', step: '序号步长', random: '添加随机数', start: '序号起始值', width: '序号位数',
        ignore_ext: '忽略扩展名', conflict: '冲突加序号' };
      Object.keys(controls).forEach(function (key) {
        controls[key].name = key;
        controls[key].setAttribute('aria-label', names[key]);
        controls[key].style.maxWidth = '100%';
      });
      Object.keys(delTypeBoxes).forEach(function (key) { delTypeBoxes[key].name = 'del_types'; delTypeBoxes[key].value = key; });
      var stats = h('div', { class: 'small', role: 'status', 'aria-live': 'polite', style: 'margin:8px 0;overflow-wrap:anywhere' });
      var tableHost = h('div', { 'data-rename-preview': 'true', style: 'min-width:0' });
      var resultHost = h('div', { 'data-rename-receipt': 'true', style: 'min-width:0' });
      var historySelect = h('select', { class: 'select', 'aria-label': '历史改名回执', style: 'min-width:0;max-width:100%;flex:1' });
      var historyRead = h('button', { class: 'btn', type: 'button' }, '读取回执');
      var historyRefresh = h('button', { class: 'btn', type: 'button' }, '刷新历史');
      var recheckBtn = h('button', { class: 'btn', type: 'button', hidden: true }, '核对后重新预览');
      var historyNote = h('div', { class: 'muted small', role: 'status', style: 'margin-top:6px;overflow-wrap:anywhere' });
      var execBtn = h('button', { class: 'btn primary', type: 'button', disabled: true }, '执行改名');
      var fillTmBtn = h('button', { class: 'btn mini', type: 'button', disabled: true }, '填入当前预览');
      var timer = null, expiryTimer = null, previewSeq = 0, historySeq = 0;
      var activePlan = null, previewFresh = false, previewLoading = false, lastRows = [];
      var lastReceipt = null, undoButton = null, receiptReload = null, historyBusy = false;
      batchState.needsReceiptCheck = !!batchState.needsReceiptCheck;
      var closeConfirm = null, tableViews = {}, tableStates = {};
      var compact = window.matchMedia('(max-width:600px)');
      var statusLabels = { completed: '已完成并核对', partial: '部分完成', rejected: '已拒绝', cancelled: '已取消', running: '正在执行' };
      var rowLabels = { unchanged: '未改动', pending: '未执行', renamed: '已改名', temporary: '停在临时名', uncertain: '位置未核实', restored: '已恢复' };
      var reasonLabels = { cancelled: '已取消', state_changed_or_unavailable: '状态变化或不可访问' };
      function signature() { return JSON.stringify(collect()); }
      function validId(value) { return typeof value === 'string' && /^[a-f0-9]{64}$/.test(value); }
      function planReady() {
        return !!activePlan && activePlan.signature === signature() && Date.now() < activePlan.expires;
      }
      function sync() {
        if (!current()) { if (batchState.view && batchState.view.sync !== sync && batchState.view.current()) batchState.view.sync(); return; }
        Object.keys(controls).forEach(function (key) { controls[key].disabled = !!batchState.activity; });
        Object.keys(delTypeBoxes).forEach(function (key) { delTypeBoxes[key].disabled = !!batchState.activity; });
        scanBtn.disabled = !!batchState.activity || previewLoading;
        scanBtn.textContent = previewLoading ? '预览中…' : '扫描预览';
        execBtn.disabled = !!batchState.activity || !planReady() || batchState.needsReceiptCheck;
        execBtn.textContent = batchState.activity && batchState.activity.phase === 'execute' ? '正在改名…' : '执行改名';
        execBtn.title = batchState.needsReceiptCheck ? '上次提交结果未核实，请先读取历史回执' : !planReady() ? '请先取得未过期的服务器预览' : '按当前服务器计划执行';
        fillTmBtn.disabled = !!batchState.activity || !previewFresh || !lastRows.length;
        historyRefresh.disabled = !!batchState.activity || historyBusy;
        historyRead.disabled = !!batchState.activity || historyBusy || !validId(historySelect.value);
        historySelect.disabled = !!batchState.activity || historyBusy;
        recheckBtn.hidden = !batchState.needsReceiptCheck;
        recheckBtn.disabled = !!batchState.activity || historyBusy;
        if (undoButton) undoButton.disabled = !!batchState.activity || !lastReceipt || lastReceipt.undo_available !== true;
        if (receiptReload) receiptReload.disabled = !!batchState.activity;
      }
      function invalidate(message) {
        if (!current() && batchState.view && batchState.view.invalidate !== invalidate && batchState.view.current()) { batchState.view.invalidate(message); return; }
        clearTimeout(expiryTimer); expiryTimer = null;
        activePlan = null; previewFresh = false; previewLoading = false; previewSeq += 1;
        if (message) stats.textContent = message;
        if (closeConfirm) closeConfirm(false);
        sync();
      }
      function notice(message) {
        if (current()) stats.textContent = message;
        else if (batchState.view && batchState.view.notice !== notice && batchState.view.current()) batchState.view.notice(message);
      }
      function historyStatus(message) {
        if (current()) historyNote.textContent = message;
        else if (batchState.view && batchState.view.historyStatus !== historyStatus && batchState.view.current()) batchState.view.historyStatus(message);
      }
      function expiry(plan) {
        clearTimeout(expiryTimer);
        expiryTimer = setTimeout(function () {
          if (!current() || activePlan !== plan) return;
          invalidate('改名预览已过期，原表格仅供参考；请重新扫描预览。');
        }, Math.max(1, plan.expires - Date.now()));
      }
      function field(label, input) {
        return h('label', { class: 'small', style: 'display:flex;align-items:center;gap:6px;min-width:0;max-width:100%' },
          h('span', { style: 'flex:none' }, label), input);
      }
      function table(host, key, rows, columns, mobileColumns) {
        rows = rows.map(function (row) { return Object.assign({ row_no: row.index }, row); });
        var saved = tableStates[key] || { order: '', asc: true, page: 1, weights: [] };
        tableStates[key] = saved;
        function draw() {
          if (!current() || !host.isConnected) return;
          if (!rows.length) { host.replaceChildren(empty('没有可显示的项目，请重新核对范围。')); return; }
          var shown = compact.matches && mobileColumns ? mobileColumns : columns;
          if (saved.order && !shown.some(function (column) { return column.key === saved.order; })) { saved.order = ''; saved.asc = true; }
          var ordered = sortRows(rows, columns, saved), pages = Math.max(1, Math.ceil(ordered.length / 200));
          saved.page = Math.max(1, Math.min(pages, saved.page));
          var head = h('tr'), body = h('tbody');
          shown.forEach(function (column) {
            var th = h('th', { class: 'sortable' + (column.numeric ? ' num' : ''), tabindex: '0',
              'aria-sort': saved.order !== column.key ? 'none' : saved.asc ? 'ascending' : 'descending',
              title: column.label + '：升序、降序、原顺序', style: 'white-space:normal;overflow-wrap:anywhere' },
              column.label + (saved.order === column.key ? (saved.asc ? ' ↑' : ' ↓') : ''));
            function order() { cycleSort(saved, column.key); saved.page = 1; draw(); }
            th.addEventListener('click', order);
            th.addEventListener('keydown', function (event) { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); order(); } });
            head.appendChild(th);
          });
          ordered.slice((saved.page - 1) * 200, saved.page * 200).forEach(function (row) {
            var tr = h('tr');
            shown.forEach(function (column) {
              var value = column.format ? column.format(row) : row[column.key];
              var td = h('td', { class: column.numeric ? 'num' : '', title: value == null ? '' : String(value),
                style: compact.matches ? 'white-space:normal;overflow-wrap:anywhere;max-width:none' : '' });
              if (column.render) column.render(td, row);
              else td.textContent = value == null ? '' : String(value);
              tr.appendChild(td);
            });
            body.appendChild(tr);
          });
          var nativeTable = h('table', { class: 'db-table', style: 'min-width:0;table-layout:fixed;width:100%' }, h('thead', null, head), body);
          var footer = h('div', { class: 'toolbar', style: 'margin-top:8px;justify-content:flex-end;flex-wrap:wrap' });
          var paging = h('div', { class: 'pager', style: 'flex-wrap:wrap;margin:0' });
          if (pages > 1) {
            pager(paging, saved.page, pages, rows.length, function (value) { saved.page = value; draw(); });
            footer.appendChild(paging);
          }
          host.replaceChildren(h('div', { class: 'table-wrap', style: 'max-width:100%;margin:0' }, nativeTable), footer);
          columnTools(nativeTable, footer, shown, rows, saved.weights, { menuHost: host });
        }
        tableViews[key] = draw; draw();
      }
      function mobileNames(td, row) {
        td.appendChild(h('div', { title: row.old }, String(row.index) + ' · ' + (row.kind === 'dir' ? '目录 · ' : '') + row.old));
        td.appendChild(h('div', { title: row.new, style: 'margin-top:4px;color:var(--link)' }, '→ ' + row.new));
      }
      function showPreview() {
        if (!lastRows.length) { tableHost.replaceChildren(empty('文件夹内没有符合当前类型的项目，可调整范围后重新扫描。')); return; }
        table(tableHost, 'preview', lastRows, [
          { key: 'row_no', label: '序号', numeric: true },
          { key: 'old', label: '原名称', format: function (row) { return (row.kind === 'dir' ? '［目录］' : '') + row.old; } },
          { key: 'new', label: '预览名称' }, { key: 'status', label: '状态' }, { key: 'ext', label: '扩展名' },
          { key: 'size', label: '大小', numeric: true, format: function (row) { return fmtBytes(row.size); } }
        ], [{ key: 'old', label: '原名称 → 预览名称', render: mobileNames }, { key: 'status', label: '状态' }]);
      }
      function load() {
        if (!current() || batchState.activity) return;
        clearTimeout(timer); timer = null;
        invalidate();
        var payload = collect(), captured = JSON.stringify(payload), sequence = previewSeq;
        state.rename_batch.path = payload.path; state.rename_batch.recursive = payload.recursive;
        state.rename_batch.filter = payload.filter; state.rename_batch.dirRename = payload.dir_rename;
        if (!payload.path) {
          lastRows = []; stats.textContent = '请填写要扫描的文件夹，再生成服务器预览。';
          tableHost.replaceChildren(); sync(); return;
        }
        previewLoading = true; stats.textContent = '正在完整扫描并核对改名范围…'; sync();
        setLoading(tableHost, '正在生成服务器预览…');
        post('/api/rename-batch/preview', payload).then(function (result) {
          if (!current() || sequence !== previewSeq || captured !== signature()) return;
          previewLoading = false;
          if (!result || !Array.isArray(result.rows)) throw new Error('服务器未返回有效预览');
          lastRows = result.rows; previewFresh = true;
          var seconds = Number(result.expires_in);
          if (result.ready === true && result.truncated !== true && validId(result.plan_id) && Number.isFinite(seconds) && seconds > 0) {
            activePlan = { id: result.plan_id, signature: captured, rows: lastRows.slice(), total: Number(result.changed || 0),
              expires: Date.now() + Math.min(300, seconds) * 1000 };
            expiry(activePlan);
          }
          stats.textContent = '共 ' + fmtNumber(result.total || 0) + ' 项 · 将改名 ' + fmtNumber(result.changed || 0) + ' 项'
            + (activePlan ? ' · 计划 ' + Math.min(300, seconds) + ' 秒内有效，规则变化即失效' : ' · 当前预览不可执行')
            + (result.note ? ' · ' + result.note : '')
            + (batchState.needsReceiptCheck ? ' · 上次提交结果未核实，请先读取历史回执' : '');
          showPreview(); sync();
        }).catch(function (error) {
          if (!current() || sequence !== previewSeq) return;
          invalidate('生成改名预览失败：' + error.message + '；请调整规则或重新扫描。');
          setError(tableHost, error, load);
        });
      }
      function schedule() {
        if (batchState.activity) return;
        invalidate('规则或范围已变化，旧预览不可执行；正在等待重新扫描…');
        clearTimeout(timer); timer = setTimeout(load, 450);
      }
      Object.keys(controls).forEach(function (key) {
        controls[key].addEventListener(controls[key].type === 'checkbox' || controls[key].tagName === 'SELECT' ? 'change' : 'input', function () {
          if ((key === 'ext_case' || key === 'new_ext') && (extCaseSel.value || newExt.value.trim())) ignoreExtCb.checked = true;
          schedule();
        });
      });
      Object.keys(delTypeBoxes).forEach(function (key) { delTypeBoxes[key].addEventListener('change', schedule); });
      fillTmBtn.addEventListener('click', function () {
        if (batchState.activity || !previewFresh || !lastRows.length) return;
        textmode.value = lastRows.map(function (row) { return row.new; }).join('\n'); schedule();
      });
      scanBtn.addEventListener('click', load);
      function confirmPlan(plan, undo, valid) {
        return new Promise(function (resolve) {
          var title = plan.review ? '核对后重新预览' : undo ? '确认撤销改名' : '确认批量改名';
          var previous = document.activeElement, finished = false;
          var dialog = h('dialog', { class: 'preview-overlay', 'aria-label': title, 'aria-modal': 'true',
            style: 'width:100%;height:100%;max-width:none;max-height:none;margin:0;border:0;box-sizing:border-box;color:var(--text)' });
          var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
          var accept = h('button', { class: 'btn primary', type: 'button' }, plan.review ? '重新预览' : undo ? '确认撤销' : '确认改名');
          var rowsHost = h('div', { style: 'min-width:0;margin-top:12px' });
          var body = h('div', { style: 'padding:12px;overflow:auto;min-height:0;overflow-wrap:anywhere' },
            h('div', null, plan.review ? '上次提交的文件操作结果仍未核实。' : (undo ? '按服务器回执反向恢复 ' : '按服务器预览改名 ') + fmtNumber(plan.total) + ' 项。'),
            h('div', { class: 'small', style: 'margin-top:8px' }, plan.review
              ? '请先核对服务端实际文件及历史回执。本操作只重新扫描当前状态，不会重发原计划，也不会自动改名；服务端既有回执和实际文件均保留。' : undo
              ? '仅使用已发生的改名步骤；文件、内容、范围或目标变化时拒绝；撤销可能部分完成，请核对回执。'
              : '范围：' + pathInput.value.trim() + '。只改文件或文件夹名称；执行中断可能留下部分结果或临时名称，请核对逐项回执。'),
            h('div', { class: 'small', role: 'status', style: 'margin-top:8px' }, plan.review ? '完成核对后才继续；默认取消。' : '计划过期或页面变化会取消确认；默认取消。'), rowsHost);
          var box = h('div', { class: 'preview-box', style: 'width:900px;max-width:100%;min-width:0' },
            h('div', { class: 'preview-caption' }, title), body,
            h('div', { class: 'toolbar', style: 'padding:12px;justify-content:flex-end;margin:0;flex-wrap:wrap' }, cancel, accept));
          function close(value) {
            if (finished) return; finished = true; clearTimeout(timeout);
            if (closeConfirm === close) closeConfirm = null;
            delete tableViews.confirm;
            if (dialog.open) dialog.close(); dialog.remove();
            if (previous && previous.isConnected) previous.focus();
            resolve(value === true && current() && valid());
          }
          closeConfirm = close;
          var timeout = setTimeout(function () { close(false); }, Math.max(1, plan.expires - Date.now()));
          cancel.addEventListener('click', function () { close(false); });
          accept.addEventListener('click', function () { close(true); });
          dialog.addEventListener('cancel', function (event) { event.preventDefault(); close(false); });
          dialog.addEventListener('click', function (event) { if (event.target === dialog) close(false); });
          dialog.addEventListener('keydown', function (event) {
            if (event.key === 'Enter') { event.preventDefault(); event.stopPropagation(); }
            if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(false); }
          });
          dialog.appendChild(box); page.appendChild(dialog);
          if (typeof dialog.showModal !== 'function') { close(false); return; }
          dialog.showModal();
          if (plan.rows.length) table(rowsHost, 'confirm', plan.rows, [{ key: 'row_no', label: '序号', numeric: true },
            { key: 'old', label: undo ? '当前位置' : '原名称' }, { key: 'new', label: undo ? '恢复目标' : '新名称' }],
            [{ key: 'old', label: undo ? '当前位置 → 恢复目标' : '原名称 → 新名称', render: mobileNames }]);
          cancel.focus();
        });
      }
      function populateHistory(items) {
        var before = historySelect.value || state.rename_batch.receiptId || '';
        batchState.knownReceipts = {};
        historySelect.replaceChildren(h('option', { value: '' }, '选择服务器历史回执'));
        (Array.isArray(items) ? items : []).forEach(function (item) {
          if (!validId(item.receipt_id)) return;
          batchState.knownReceipts[item.receipt_id] = true;
          historySelect.appendChild(h('option', { value: item.receipt_id },
            (item.action === 'undo' ? '撤销' : '改名') + ' · ' + (statusLabels[item.status] || '待核对')
            + ' · ' + fmtNumber(item.total || 0) + ' 项 · ' + item.receipt_id.slice(0, 8)));
        });
        if (Array.from(historySelect.options).some(function (option) { return option.value === before; })) historySelect.value = before;
        historyNote.textContent = '仅保留当前服务进程内最近 24 小时、最多 32 份回执。提交响应丢失时可刷新历史再读取；服务重启后不可恢复。';
        sync();
      }
      function refreshHistory() {
        if (!current()) {
          if (batchState.view && batchState.view.refreshHistory !== refreshHistory && batchState.view.current()) return batchState.view.refreshHistory();
          return Promise.resolve();
        }
        if (!current() || historyBusy) return Promise.resolve();
        var sequence = ++historySeq; historyBusy = true; sync(); historyNote.textContent = '正在读取服务器回执历史…';
        return api('/api/rename-batch').then(function (overview) {
          if (current() && sequence === historySeq) populateHistory(overview.receipts);
        }).catch(function (error) {
          if (current() && sequence === historySeq) historyNote.textContent = '读取历史失败：' + error.message + '；请点击刷新历史重试。';
        }).finally(function () { if (current() && sequence === historySeq) { historyBusy = false; sync(); } });
      }
      function showReceipt(result, preserved, submitted) {
        if (!result || !validId(result.receipt_id) || !Array.isArray(result.rows) || !statusLabels[result.status]) throw new Error('未取得有效执行回执');
        batchState.lastReceipt = result; state.rename_batch.receiptId = result.receipt_id;
        if (!preserved && (submitted === true || !batchState.needsReceiptCheck
          || (batchState.unknownPriorReceipts && !batchState.unknownPriorReceipts[result.receipt_id]))) {
          batchState.needsReceiptCheck = false; batchState.unknownPriorReceipts = null;
        }
        if (!current()) {
          if (batchState.view && batchState.view.showReceipt !== showReceipt && batchState.view.current()) batchState.view.showReceipt(result, preserved, submitted);
          return;
        }
        lastReceipt = result;
        var rowsHost = h('div', { style: 'margin-top:8px;min-width:0' });
        undoButton = h('button', { class: 'btn', type: 'button', disabled: true }, '预览撤销');
        var readAgain = h('button', { class: 'btn', type: 'button' }, '重新读取回执');
        receiptReload = readAgain;
        readAgain.addEventListener('click', function () { readReceipt(result.receipt_id); });
        undoButton.addEventListener('click', function () { startUndo(result.receipt_id); });
        var errors = {};
        (result.failed || []).forEach(function (item) { errors[item.index] = reasonLabels[item.reason] || '未完成，请核对实际状态'; });
        var rows = result.rows.map(function (row) { return Object.assign({}, row, { outcome: (rowLabels[row.state] || '未核实') + (errors[row.index] ? ' · ' + errors[row.index] : '') }); });
        resultHost.replaceChildren(h('div', { class: 'card', style: 'margin-top:12px;min-width:0' },
          h('div', { class: 'toolbar' }, h('span', { class: 'row-title' }, (result.action === 'undo' ? '撤销回执' : '改名回执') + ' · ' + statusLabels[result.status]),
            h('span', { class: 'spacer' }), readAgain, undoButton),
          h('div', { class: 'small', role: 'status', style: 'overflow-wrap:anywhere' },
            '共 ' + fmtNumber(result.total || 0) + ' 项 · 当前已变化 ' + fmtNumber(result.renamed || 0) + ' 项 · 待处理或核实 ' + fmtNumber(result.remaining || 0) + ' 项'),
          h('div', { class: 'small', style: 'margin-top:6px;overflow-wrap:anywhere' },
            result.note || '请核对逐项实际位置；不会自动回滚或重发。'),
          h('div', { class: 'muted small', style: 'margin-top:6px;overflow-wrap:anywhere' },
            '下方“当前位置”按服务器实际步骤显示，可能是临时名。撤销前会重新核对并再次确认。'), rowsHost));
        table(rowsHost, 'receipt', rows, [{ key: 'row_no', label: '序号', numeric: true },
          { key: 'old', label: '原始路径' }, { key: 'new', label: '当前位置' }, { key: 'outcome', label: '结果' }],
          [{ key: 'old', label: '原始路径 → 当前位置', render: mobileNames }, { key: 'outcome', label: '结果' }]);
        sync();
      }
      function readReceipt(id) {
        if (!current() || batchState.activity || !validId(id)) return;
        var op = { phase: 'receipt', receiptId: id }; batchState.activity = op; sync();
        historyNote.textContent = '正在读取已有回执；不会重新执行文件操作…';
        post('/api/rename-batch/receipt', { receipt_id: id }).then(function (result) {
          if (batchState.activity !== op) return;
          invalidate('已读取实际回执；改名范围可能已变化，再次改名前请重新扫描。'); showReceipt(result);
          historyStatus(batchState.needsReceiptCheck
            ? '已显示历史回执；这份回执在本次提交前已存在，上次提交结果仍未核实。请核对实际文件及新的回执，必要时使用“核对后重新预览”。'
            : '已读取服务器实际回执；请核对当前位置与结果。');
        }).catch(function (error) {
          if (batchState.activity === op) historyStatus('读取回执失败：' + error.message + '；执行可能尚未返回，请稍后刷新历史核对。');
        }).finally(function () { if (batchState.activity === op) batchState.activity = null; sync(); });
      }
      function mutation(op, plan, undo) {
        if (!current() || batchState.activity !== op) return Promise.resolve();
        invalidate(); op.phase = undo ? 'undo-execute' : 'execute'; sync();
        batchState.unknownPriorReceipts = Object.assign({}, batchState.knownReceipts || {});
        if (batchState.lastReceipt) batchState.unknownPriorReceipts[batchState.lastReceipt.receipt_id] = true;
        batchState.needsReceiptCheck = true;
        stats.textContent = undo ? '正在按服务器计划撤销，请等待实际回执…' : '正在按服务器计划改名，请等待实际回执…';
        return post('/api/rename-batch/' + (undo ? 'undo-execute' : 'execute'), { plan_id: plan.id, confirmed: true })
          .then(function (result) {
            if (result && validId(result.receipt_id)) state.rename_batch.receiptId = result.receipt_id;
            if (batchState.activity !== op) return;
            showReceipt(result, false, true);
            notice((undo ? '撤销' : '改名') + statusLabels[result.status] + '；请核对回执，再扫描当前目录。');
            return refreshHistory();
          }).catch(function (error) {
            batchState.needsReceiptCheck = true;
            if (batchState.activity !== op) return;
            notice('提交结果未核实：' + error.message + '。不会自动重发；请刷新历史并读取实际回执后再操作。');
            return refreshHistory();
          });
      }
      execBtn.addEventListener('click', function () {
        if (batchState.activity || batchState.needsReceiptCheck || !planReady()) { sync(); return; }
        clearTimeout(timer); timer = null;
        var chosen = activePlan, op = { phase: 'confirm' }; batchState.activity = op; sync();
        var plan = { id: chosen.id, total: chosen.total, expires: chosen.expires,
          rows: chosen.rows.filter(function (row) { return row.old !== row.new; }) };
        confirmPlan(plan, false, function () { return batchState.activity === op && activePlan === chosen && planReady(); }).then(function (accepted) {
          if (!current() || batchState.activity !== op) return;
          if (!accepted) { stats.textContent = planReady() ? '已取消确认，未提交改名。' : '确认已取消或计划已失效，请重新扫描。'; return; }
          return mutation(op, plan, false);
        }).finally(function () { if (batchState.activity === op) batchState.activity = null; sync(); });
      });
      function startUndo(id) {
        if (!current() || batchState.activity || !lastReceipt || lastReceipt.receipt_id !== id || !lastReceipt.undo_available) return;
        clearTimeout(timer); timer = null; invalidate('正在重新核对实际改名步骤与撤销范围…');
        var op = { phase: 'undo-preview' }; batchState.activity = op; sync();
        post('/api/rename-batch/undo-preview', { receipt_id: id }).then(function (result) {
          if (batchState.activity !== op) return;
          if (!current()) { notice('页面已变化，撤销预览已失效；请重新读取回执并预览撤销。'); return; }
          var seconds = Number(result && result.expires_in);
          if (!result || result.ready !== true || !validId(result.plan_id) || !Array.isArray(result.rows) || !Number.isFinite(seconds) || seconds <= 0) throw new Error('未取得可执行的撤销计划');
          var plan = { id: result.plan_id, rows: result.rows, total: result.total,
            expires: Date.now() + Math.min(300, seconds) * 1000 };
          op.phase = 'undo-confirm'; sync();
          return confirmPlan(plan, true, function () { return batchState.activity === op && Date.now() < plan.expires; }).then(function (accepted) {
            if (!current() || batchState.activity !== op) return;
            if (!accepted) { stats.textContent = '已取消撤销确认或计划已过期；未提交撤销。'; return; }
            return mutation(op, plan, true);
          });
        }).catch(function (error) {
          if (current() && batchState.activity === op) stats.textContent = '撤销预览失败：' + error.message + '；保留现有回执，请重新读取并核对实际位置。';
        }).finally(function () { if (batchState.activity === op) batchState.activity = null; sync(); });
      }
      historySelect.addEventListener('change', sync);
      historyRead.addEventListener('click', function () { readReceipt(historySelect.value); });
      historyRefresh.addEventListener('click', function () { if (!batchState.activity) refreshHistory(); });
      recheckBtn.addEventListener('click', function () {
        if (batchState.activity || !batchState.needsReceiptCheck) return;
        invalidate();
        var op = { phase: 'review' }; batchState.activity = op; sync();
        confirmPlan({ review: true, rows: [], total: 0, expires: Date.now() + 60000 }, false,
          function () { return batchState.activity === op; }).then(function (accepted) {
          if (!current() || batchState.activity !== op) return;
          if (!accepted) { notice('未核实状态保留；请先核对实际文件及历史回执。'); return; }
          batchState.needsReceiptCheck = false; batchState.unknownPriorReceipts = null; batchState.activity = null; load();
        }).finally(function () { if (batchState.activity === op) batchState.activity = null; sync(); });
      });
      function resizeTables() { Object.keys(tableViews).forEach(function (key) { tableViews[key](); }); }
      if (compact.addEventListener) compact.addEventListener('change', resizeTables);
      else compact.addListener(resizeTables);
      var cleanupObserver = new MutationObserver(function () {
        if (current()) return;
        clearTimeout(timer); clearTimeout(expiryTimer); previewSeq += 1; historySeq += 1;
        if (closeConfirm) closeConfirm(false);
        if (compact.removeEventListener) compact.removeEventListener('change', resizeTables);
        else compact.removeListener(resizeTables);
        cleanupObserver.disconnect();
      });
      cleanupObserver.observe(document.body, { childList: true, subtree: true });

      function buildFileTimeCard(host) {
        var timeState = batchState.file_time || (batchState.file_time = {});
        if (!timeState.restored) {
          timeState.restored = true;
          try {
            var saved = JSON.parse(sessionStorage.getItem('file-time-pending') || 'null');
            if (saved && /^[0-9a-f]{32}$/.test(saved.service_id)
                && /^[0-9a-f]{32}$/.test(saved.request_id)) {
              timeState.serviceId = saved.service_id; timeState.requestId = saved.request_id;
              timeState.jobId = saved.job_id || ''; timeState.pending = true;
            }
          } catch (_) {}
        }
        var previewSerial = 0;
        var previewKey = '';
        var readyCount = 0;
        var watching = '';
        var watchSerial = 0;
        var epochSerial = 0;
        var recoveryServiceId = '';
        var recoveryBusy = false;
        var modeSel = h('select', { class: 'select' },
          h('option', { value: 'set' }, '指定时间'),
          h('option', { value: 'offset' }, '偏移量'),
          h('option', { value: 'name' }, '按文件名时间'));
        var valueInput = h('input', {
          class: 'input', type: 'datetime-local', style: 'width:200px'
        });
        var offsetInput = h('input', {
          class: 'input', value: '+0h', placeholder: '如 +2h / -210m / -30s',
          style: 'width:140px'
        });
        var modeHint = h('span', { class: 'muted small' });
        var prevBtn = h('button', { class: 'btn', type: 'button' }, '预览');
        var applyBtn = h('button', {
          class: 'btn primary', type: 'button', disabled: true
        }, '应用');
        var statLine = h('div', {
          class: 'muted small', style: 'margin:8px 0'
        }, '只改文件的修改 / 创建 / 访问时间，不改文件名与内容；'
          + '范围沿用上方「文件夹 / 子文件夹 / 类型」。');
        var tableHost = h('div');
        var jobHost = h('div');
        var checkBtn = h('button', { class: 'btn', type: 'button', disabled: !timeState.pending }, '查询本次结果');
        var recoverBtn = h('button', { class: 'btn', type: 'button', hidden: true, disabled: true }, '核对后重新预览');
        var scopeLine = h('div', { class: 'muted small', style: 'margin:8px 0' });
        var scopeBtn = h('button', { class: 'btn', type: 'button' }, '选择文件范围');
        scopeBtn.addEventListener('click', function () { showTab('rename'); });

        function savePending() {
          try {
            if (timeState.pending) sessionStorage.setItem('file-time-pending', JSON.stringify({
              service_id: timeState.serviceId, request_id: timeState.requestId, job_id: timeState.jobId || ''
            }));
            else sessionStorage.removeItem('file-time-pending');
            return true;
          } catch (_) { return false; }
        }

        function active() { return current() && host.isConnected; }

        function invalidate() {
          previewSerial += 1; previewKey = ''; readyCount = 0; applyBtn.disabled = true;
          scopeLine.textContent = '文件范围：' + (pathInput.value.trim() || '尚未选择文件夹')
            + (recursiveCb.checked ? '（含子文件夹）' : '（仅本层）');
        }

        function lockControls() {
          prevBtn.disabled = !!timeState.pending || recoveryBusy;
          applyBtn.disabled = true;
          modeSel.disabled = !!timeState.pending || recoveryBusy;
          valueInput.disabled = !!timeState.pending || recoveryBusy || modeSel.value !== 'set';
          offsetInput.disabled = !!timeState.pending || recoveryBusy || modeSel.value !== 'offset';
          checkBtn.disabled = !timeState.pending || recoveryBusy;
          recoverBtn.hidden = !timeState.pending || !recoveryServiceId;
          recoverBtn.disabled = !timeState.pending || !recoveryServiceId || recoveryBusy;
        }

        function serviceId(result) {
          return result && typeof result.service_id === 'string' && result.service_id.length === 32 && /^[0-9a-f]{32}$/.test(result.service_id)
            ? result.service_id : '';
        }

        function refreshRecovery() {
          if (!active() || !timeState.pending || recoveryBusy) return;
          var serial = ++epochSerial, prior = timeState.serviceId, request = timeState.requestId;
          api('/api/file-time').then(function (result) {
            if (!active() || !timeState.pending || recoveryBusy || serial !== epochSerial
                || timeState.serviceId !== prior || timeState.requestId !== request) return;
            var latest = serviceId(result);
            recoveryServiceId = latest && latest !== prior ? latest : '';
            lockControls();
          }).catch(function () {
            if (active() && serial === epochSerial && !recoveryBusy) {
              recoveryServiceId = ''; lockControls();
            }
          });
        }

        function confirmRecovery() {
          return new Promise(function (resolve) {
            var previous = document.activeElement, finished = false;
            var dialog = h('dialog', { class: 'preview-overlay', 'aria-label': '核对后重新预览', 'aria-modal': 'true',
              style: 'width:100%;height:100%;max-width:none;max-height:none;margin:0;border:0;box-sizing:border-box;color:var(--text)' });
            var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
            var accept = h('button', { class: 'btn primary', type: 'button' }, '已核对，重新预览');
            var box = h('div', { class: 'preview-box', style: 'width:720px;max-width:100%;min-width:0' },
              h('div', { class: 'preview-caption' }, '核对后重新预览'),
              h('div', { style: 'padding:12px;overflow:auto;overflow-wrap:anywhere' },
                h('div', null, '上次时间修改的执行结果无法在当前服务中核查，可能已经部分完成。'),
                h('div', { style: 'margin-top:8px' }, '请确认旧任务已经停止，并已逐项核对所选文件的当前时间。'),
                h('div', { style: 'margin-top:8px' }, '确认后仅允许重新预览，不会重发旧任务或自动应用偏移；实际文件及已有结果均保留。默认取消。')),
              h('div', { class: 'toolbar', style: 'padding:12px;justify-content:flex-end;margin:0;flex-wrap:wrap' }, cancel, accept));
            function close(value) {
              if (finished) return; finished = true; clearTimeout(timeout); observer.disconnect();
              if (dialog.open) dialog.close(); dialog.remove();
              if (previous && previous.isConnected) previous.focus();
              resolve(value === true && active());
            }
            var observer = new MutationObserver(function () { if (!active()) close(false); });
            var timeout = setTimeout(function () { close(false); }, 60000);
            cancel.addEventListener('click', function () { close(false); });
            accept.addEventListener('click', function () { close(true); });
            dialog.addEventListener('cancel', function (event) { event.preventDefault(); close(false); });
            dialog.addEventListener('click', function (event) { if (event.target === dialog) close(false); });
            dialog.addEventListener('keydown', function (event) {
              if (event.key === 'Enter') { event.preventDefault(); event.stopPropagation(); }
              if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(false); }
            });
            dialog.appendChild(box); host.appendChild(dialog);
            observer.observe(document.body, { childList: true, subtree: true });
            if (typeof dialog.showModal !== 'function') { close(false); return; }
            try { dialog.showModal(); cancel.focus(); } catch (_) { close(false); }
          });
        }

        function recoverPreview() {
          if (!active() || !timeState.pending || recoveryBusy || !recoveryServiceId) return;
          var prior = timeState.serviceId, request = timeState.requestId, reviewed = recoveryServiceId;
          recoveryBusy = true; epochSerial += 1; lockControls();
          confirmRecovery().then(function (accepted) {
            if (!accepted || !active() || !timeState.pending
                || timeState.serviceId !== prior || timeState.requestId !== request) return;
            return api('/api/file-time').then(function (result) {
              if (!active() || !timeState.pending || timeState.serviceId !== prior || timeState.requestId !== request) return;
              var latest = serviceId(result);
              if (!latest || latest === prior || latest !== reviewed) {
                recoveryServiceId = latest && latest !== prior ? latest : '';
                statLine.textContent = '服务状态已变化或无法核查；再次应用保持暂停，请重新查询并核对。';
                return;
              }
              try {
                sessionStorage.removeItem('file-time-pending');
                if (sessionStorage.getItem('file-time-pending') !== null) throw new Error('pending retained');
              } catch (_) {
                savePending();
                statLine.textContent = '待核查编号未能清除；再次应用保持暂停，请保留本页并重试核对。';
                return;
              }
              timeState.pending = false; timeState.serviceId = latest;
              timeState.requestId = ''; timeState.jobId = '';
              recoveryServiceId = ''; watching = ''; watchSerial += 1;
              jobHost.replaceChildren(); tableHost.replaceChildren(); invalidate();
              statLine.textContent = '已确认旧任务停止并完成人工核对；请按当前文件时间重新预览，应用仍需再次确认。';
            }).catch(function () {
              if (active()) {
                recoveryServiceId = '';
                statLine.textContent = '当前服务状态读取失败；再次应用保持暂停，请重新查询并核对。';
              }
            });
          }).finally(function () {
            recoveryBusy = false;
            if (active()) lockControls();
          });
        }

        function payload() {
          return {
            path: pathInput.value.trim(),
            recursive: recursiveCb.checked,
            filter: filterSel.value,
            mode: modeSel.value,
            value: valueInput.value,
            offset: offsetInput.value
          };
        }

        function syncMode() {
          var mode = modeSel.value;
          modeHint.textContent = mode === 'set'
            ? '按指定时间写入修改 / 创建 / 访问时间'
            : (mode === 'offset' ? '在当前时间上整体加减'
              : '从文件名里的日期推断，识别不到会跳过');
          invalidate(); lockControls();
        }

        function renderRows(data) {
          var ready = data.ready || 0;
          statLine.textContent = '共 ' + fmtNumber(data.total) + ' 个文件 · 可应用 '
            + fmtNumber(ready)
            + ' · 应用前会再次计算并二次确认';
          var rows = data.rows || [];
          if (!rows.length) {
            tableHost.replaceChildren(empty('文件夹内没有符合条件的文件。'));
            applyBtn.disabled = true;
            return;
          }
          var head = h('tr');
          ['序号', '文件', '当前修改时间', '当前创建时间', '新修改时间',
            '新创建时间', '状态'].forEach(function (title, index) {
            head.appendChild(h('th', {
              class: index === 0 ? 'num' : ''
            }, title));
          });
          var body = h('tbody');
          rows.forEach(function (row) {
            body.appendChild(h('tr', null,
              h('td', { class: 'num' }, row.index),
              h('td', { class: 'ellipsis' }, row.name),
              h('td', null, row.mtime),
              h('td', null, row.ctime),
              h('td', {
                style: row.status === '跳过' ? 'color: var(--danger)' : ''
              }, row.new_mtime),
              h('td', null, row.new_ctime),
              h('td', null, row.status)));
          });
          tableHost.replaceChildren(h('div', { class: 'table-wrap' },
            h('table', { class: 'db-table' },
              h('thead', null, head), body)));
          readyCount = ready;
          applyBtn.disabled = !!timeState.pending || !ready;
        }

        function preview() {
          if (timeState.pending) return;
          var data = payload();
          if (!data.path) {
            toast('请先在上方填写文件夹', 'warning');
            return;
          }
          setLoading(tableHost, '正在计算新时间…');
          var serial = ++previewSerial;
          var key = JSON.stringify(data);
          previewKey = ''; readyCount = 0; prevBtn.disabled = true;
          applyBtn.disabled = true;
          post('/api/file-time/preview', data).then(function (result) {
            if (!active() || timeState.pending || serial !== previewSerial || key !== JSON.stringify(payload())) return;
            previewKey = key;
            renderRows(result);
          })
            .catch(function (error) {
              if (active() && serial === previewSerial) setError(tableHost, error, preview);
            }).finally(function () { if (active() && !timeState.pending) prevBtn.disabled = false; });
        }

        function showReceipt(job) {
          if (!active()) return;
          var result = job.result;
          if (!result || !Array.isArray(result.rows) || result.uncertain) {
            statLine.textContent = '执行结果未能完整核查，请先核对文件时间；本页暂停再次应用。可继续查询本次结果。';
            timeState.pending = true; savePending(); lockControls();
            return;
          }
          var body = h('tbody');
          result.rows.forEach(function (row) {
            body.appendChild(h('tr', null, h('td', { class: 'num' }, row.index + 1),
              h('td', null, row.name || '文件 ' + (row.index + 1)), h('td', null, row.status)));
          });
          tableHost.replaceChildren(h('div', { class: 'table-wrap' }, h('table', { class: 'db-table' },
            h('thead', null, h('tr', null, h('th', null, '序号'), h('th', null, '文件'), h('th', null, '执行结果'))), body)));
          statLine.textContent = result.summary || ('已修改 ' + result.applied + ' 个文件');
          if (result.stopped) statLine.textContent += '；已停止后续文件，已完成部分保留。';
          statLine.textContent += ' 再次操作前请重新预览。';
          timeState.pending = false; timeState.jobId = ''; timeState.requestId = '';
          savePending(); invalidate(); lockControls();
        }

        function watch(jobId) {
          if (!active() || watching === jobId) return;
          var serial = ++watchSerial;
          watching = jobId; timeState.jobId = jobId; savePending();
          watchJob(jobHost, jobId, null, { cancelable: true, indeterminate: true,
            preserveCancelledProgress: true, preserveErrorProgress: true, clearPollErrorOnSuccess: true,
            onSettled: function (job) { if (serial !== watchSerial) return; watching = ''; showReceipt(job); },
            onPollError: function () {
              if (serial !== watchSerial) return;
              watching = '';
              if (active()) statLine.textContent = '任务状态读取失败；再次应用已暂停，请查询本次结果。';
            }
          });
        }

        function acceptStatus(result) {
          if (!active()) return;
          if (result.found && result.job) {
            var job = result.snapshot;
            if (job && ['done', 'error', 'cancelled'].indexOf(job.status) >= 0) {
              watching = ''; jobHost.replaceChildren(); showReceipt(job);
            } else watch(result.job);
          } else if (result.found && result.state === 'rejected') {
            timeState.pending = false; timeState.requestId = ''; savePending();
            invalidate(); lockControls();
            statLine.textContent = '本次任务未启动，没有修改文件时间；请重新预览后再操作。';
          } else {
            statLine.textContent = '尚未找到可核查的本次回执；再次应用已暂停。请继续查询并核对文件时间。';
          }
        }

        function queryStatus() {
          if (!timeState.pending || checkBtn.disabled) return;
          var prior = timeState.serviceId, request = timeState.requestId;
          checkBtn.disabled = true;
          post('/api/file-time/status', { service_id: prior, request_id: request })
            .then(function (result) {
              if (timeState.pending && timeState.serviceId === prior && timeState.requestId === request) acceptStatus(result);
            }).catch(function () {
              if (active() && timeState.pending && timeState.serviceId === prior && timeState.requestId === request)
                statLine.textContent = '无法查询本次执行结果，请核对文件时间；再次应用保持暂停。';
            }).finally(function () {
              if (active() && timeState.serviceId === prior && timeState.requestId === request) { lockControls(); refreshRecovery(); }
            });
        }

        applyBtn.addEventListener('click', function () {
          if (timeState.pending || !readyCount || previewKey !== JSON.stringify(payload())) return;
          var data = payload();
          if (!window.confirm('将修改「' + data.path + '」下文件的时间。\n\n'
            + '只改时间元数据，不改文件名与内容；无法计算的文件会跳过。\n\n'
            + '确定继续？')) {
            return;
          }
          if (!window.crypto || !window.crypto.getRandomValues || !timeState.serviceId) {
            toast('任务保护不可用，请刷新页面后再试', 'error'); return;
          }
          var bytes = new Uint8Array(16); window.crypto.getRandomValues(bytes);
          timeState.requestId = Array.prototype.map.call(bytes, function (n) { return n.toString(16).padStart(2, '0'); }).join('');
          timeState.pending = true; timeState.jobId = '';
          if (!savePending()) {
            timeState.pending = false; timeState.requestId = '';
            toast('无法保存本次任务编号，已停止提交', 'error'); return;
          }
          invalidate(); lockControls();
          statLine.textContent = '正在提交时间修改任务；请等待执行回执。';
          var submittedService = timeState.serviceId, submittedRequest = timeState.requestId;
          post('/api/file-time/apply', Object.assign(data, { confirmed: true,
            service_id: submittedService, request_id: submittedRequest }))
            .then(function (result) {
              if (timeState.pending && timeState.serviceId === submittedService && timeState.requestId === submittedRequest) acceptStatus(result);
            }).catch(function () {
              if (active() && timeState.pending && timeState.serviceId === submittedService && timeState.requestId === submittedRequest) {
                statLine.textContent = '提交响应丢失或任务未获确认；再次应用已暂停，请查询本次结果。';
                refreshRecovery();
              }
            });
        });
        checkBtn.addEventListener('click', queryStatus);
        recoverBtn.addEventListener('click', recoverPreview);
        prevBtn.addEventListener('click', preview);
        modeSel.addEventListener('change', syncMode);
        [valueInput, offsetInput, pathInput].forEach(function (input) { input.addEventListener('input', invalidate); });
        [recursiveCb, filterSel].forEach(function (input) { input.addEventListener('change', invalidate); });
        syncMode();

        host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
          h('div', { class: 'row-title', style: 'margin-bottom:8px' },
            '时间修改'),
          h('div', { class: 'toolbar' },
            h('span', { class: 'muted small' }, '方式'), modeSel,
            valueInput, offsetInput, modeHint,
            h('span', { style: 'flex:1' }), prevBtn, applyBtn, checkBtn),
          h('div', { class: 'toolbar' }, scopeLine, scopeBtn, recoverBtn),
          statLine,
          jobHost, tableHost));
        if (timeState.pending) {
          statLine.textContent = '保留了上次待核查任务；请查询本次结果，确认完成前暂停再次应用。';
          queryStatus();
        } else {
          api('/api/file-time').then(function (result) {
            if (active() && !timeState.pending) timeState.serviceId = result.service_id;
          }).catch(function () {
            if (active()) statLine.textContent = '任务服务读取失败，请刷新页面后再试。';
          });
        }
      }

      var renameHost = h('div', { style: 'min-width:0' });
      var timeHost = h('div');
      var tabRenameBtn = h('button', { class: 'btn primary', type: 'button' }, '批量改名');
      var tabTimeBtn = h('button', { class: 'btn', type: 'button' }, '时间修改');
      function showTab(which) {
        renameHost.style.display = which === 'time' ? 'none' : '';
        timeHost.style.display = which === 'time' ? '' : 'none';
        tabRenameBtn.className = which === 'time' ? 'btn' : 'btn primary';
        tabTimeBtn.className = which === 'time' ? 'btn primary' : 'btn';
        state.rename_batch.tab = which === 'time' ? 'time' : 'rename';
      }
      tabRenameBtn.addEventListener('click', function () { showTab('rename'); });
      tabTimeBtn.addEventListener('click', function () { showTab('time'); });
      root.appendChild(h('div', { class: 'toolbar', style: 'margin-bottom:12px' }, tabRenameBtn, tabTimeBtn));
      root.appendChild(renameHost); root.appendChild(timeHost);
      buildFileTimeCard(timeHost); showTab(state.rename_batch.tab === 'time' ? 'time' : 'rename');
      renameHost.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px;min-width:0' },
        h('div', { class: 'toolbar', style: 'margin-bottom:0' }, field('文件夹', pathInput),
          h('label', { class: 'check' }, recursiveCb, ' 包含子文件夹'), h('label', { class: 'check' }, dirRenameCb, ' 文件夹改名'),
          field('类型', filterSel), h('span', { class: 'spacer' }), scanBtn)));
      pathInput.parentElement.style.flex = '1 1 320px';
      renameHost.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px;min-width:0' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '改名规则'),
        h('div', { class: 'toolbar' }, field('模板', template)),
        h('div', { class: 'toolbar' }, field('前缀', prefix), field('后缀', suffix)),
        h('div', { class: 'toolbar' }, field('查找', find), field('替换为', replaceTo),
          h('label', { class: 'check' }, regexCb, ' 正则表达式'), h('label', { class: 'check' }, replaceAllCb, ' 替换全部'),
          h('label', { class: 'check' }, replaceCaseCb, ' 区分大小写')),
        h('div', { class: 'toolbar' }, field('大小写', caseSel), field('全半角', convertSel)),
        h('div', { class: 'toolbar' }, field('扩展名', extCaseSel), field('改为', newExt),
          h('span', { class: 'muted small' }, '扩展名规则生效时自动勾选“忽略扩展名”。')),
        h('div', { class: 'toolbar' }, field('关键词插入', kwInput), field('插入文本', kwText),
          h('label', { class: 'check' }, kwAfterCb, ' 关键词后面')),
        h('div', { class: 'toolbar' }, field('位置插入', posText), field('位置', posIdx),
          h('label', { class: 'check' }, fromRightCb, ' 从右往左'), h('span', { class: 'muted small' }, '位置 0 表示开头 / 末尾。')),
        h('div', { class: 'toolbar' }, h('label', { class: 'check' }, numberingCb, ' 添加序号'), field('位置', numModeSel),
          field('起始', startInput), field('步长', stepInput), field('位数', widthInput)),
        h('div', { class: 'toolbar' }, h('label', { class: 'check' }, randomCb, ' 随机数'),
          h('label', { class: 'check' }, ignoreExtCb, ' 忽略扩展名'), h('label', { class: 'check' }, conflictCb, ' 冲突加序号')),
        h('div', { class: 'row-title', style: 'margin-top:12px;margin-bottom:8px' }, '删除字符'),
        delTypeRow, delPosRow, delKwRow,
        h('div', { class: 'toolbar', style: 'margin-top:12px;margin-bottom:8px' }, h('span', { class: 'row-title' }, '逐行命名'),
          h('span', { class: 'muted small' }, '每行一个完整新文件名，按扫描原顺序匹配，优先于规则。'),
          h('span', { class: 'spacer' }), fillTmBtn), textmode,
        h('div', { class: 'muted small', style: 'margin-top:6px' }, '预览排序仅改变显示；逐行命名、执行范围和序号仍按扫描原顺序。')));
      template.style.width = '100%'; template.style.minWidth = '0'; template.parentElement.style.width = '100%';
      renameHost.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px;min-width:0' },
        h('div', { class: 'toolbar' }, h('span', { class: 'row-title' }, '服务器预览'), h('span', { class: 'spacer' }), execBtn), stats, tableHost));
      renameHost.appendChild(resultHost);
      renameHost.appendChild(h('div', { class: 'card', style: 'margin-top:12px;min-width:0' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '历史回执'),
        h('div', { class: 'toolbar', style: 'margin-bottom:0' }, historySelect, historyRead, historyRefresh, recheckBtn), historyNote));
      batchState.view = { current: current, sync: sync, invalidate: invalidate, notice: notice, historyStatus: historyStatus,
        showReceipt: showReceipt, refreshHistory: refreshHistory };
      populateHistory(data.receipts);
      if (batchState.lastReceipt) showReceipt(batchState.lastReceipt, true);
      sync();
      if (batchState.activity) notice('上次操作仍在等待服务器回执；不会重复提交。');
      else load();
    }).catch(function (error) {
      if (current()) setError(root, error, function () { renderRenameBatch(root); });
    });
  }

  function renderImageSorter(root) {
    window.renderImageSorterWorkflow(root, {
      h: h, api: api, post: post, watchJob: watchJob, state: state.image_sorter,
      withToken: withToken, fmtBytes: fmtBytes, cycleSort: cycleSort, sortRows: sortRows, columnTools: columnTools,
      isCurrent: function () { return state.route === 'image_sorter'; }
    });
  }
  function createSummaryTcdocForward(text, sourceName, onBusyChange) {
    var hasText = !!String(text || '').trim();
    var openBtn = h('button', { class: 'btn', type: 'button', disabled: !hasText },
      '转发到腾讯文档');
    var panel = h('div');
    var wrapper = h('div', { style: 'margin-top:12px;min-width:0' }, openBtn, panel);
    var preview = null;
    var submittedOldValue = null;
    var busy = false;
    var query = h('input', { class: 'input grow', type: 'text',
      maxlength: 200, placeholder: '日期、标题或账号（可选）' });
    var search = h('button', { class: 'btn', type: 'button' }, '重新匹配');
    var rows = h('select', { class: 'select grow', 'aria-label': '选择直播记录',
      style: 'width:100%;max-width:100%;min-width:0' });
    var oldValue = h('pre', { class: 'log-box', style: 'max-height:180px' });
    var newValue = h('pre', { class: 'log-box', style: 'max-height:260px' }, text);
    var message = h('div', { class: 'muted small', role: 'status',
      'aria-live': 'polite', style: 'margin:8px 0' });
    var apply = h('button', { class: 'btn primary', type: 'button', disabled: true },
      '确认写入此记录');
    var jobHost = h('div');

    function recordLabel(row) {
      return row.label || [row.date, row.title, row.account, row.platform, row.record_id]
        .filter(Boolean).join(' · ');
    }
    function setBusy(value) {
      if (busy === value) return;
      busy = value;
      if (onBusyChange) onBusyChange(value);
    }
    function selectedRow() {
      return preview && (preview.rows || []).find(function (row) {
        return row.record_id === rows.value;
      });
    }
    function sync() {
      openBtn.disabled = busy || !hasText;
      search.disabled = busy;
      query.disabled = busy;
      rows.disabled = busy || !preview;
      var row = selectedRow();
      oldValue.textContent = row ? (row.old_value || '（空）')
        : submittedOldValue !== null ? submittedOldValue : '请先选择一条直播记录';
      apply.disabled = busy || !row || !preview;
    }
    function prepare() {
      if (busy) return;
      setBusy(true);
      preview = null;
      submittedOldValue = null;
      rows.replaceChildren(h('option', { value: '' }, '正在读取直播记录…'));
      message.textContent = '正在读取云端候选记录…';
      sync();
      post('/api/tools/livestream-summary/tcdoc/preview', {
        text: text, source_name: sourceName || '', query: query.value.trim()
      }).then(function (result) {
        watchJob(jobHost, result.job, function (job) {
          preview = job.result || {};
          rows.replaceChildren(h('option', { value: '' }, '请选择目标直播记录'));
          (preview.rows || []).forEach(function (row) {
            rows.appendChild(h('option', { value: row.record_id },
              recordLabel(row)));
          });
          newValue.textContent = preview.new_value || text;
          var rowsLoaded = (preview.rows || []).length;
          message.textContent = rowsLoaded
            ? ('已读取 ' + rowsLoaded + ' 场；选择一场，核对原摘要后确认写入。')
            : '没有匹配记录，请更换查询条件后重新匹配。';
        }, { cancelable: true, indeterminate: true,
          onSettled: function (job) {
            setBusy(false);
            if (job.status === 'error') message.textContent = '预览失败：' + job.error;
            if (job.status === 'cancelled') message.textContent = '预览已取消';
            sync();
          },
          onPollError: function (_error, retry) { setTimeout(retry, 1400); }
        });
      }).catch(function (error) {
        setBusy(false);
        message.textContent = '预览失败：' + error.message;
        sync();
      });
    }
    openBtn.addEventListener('click', function () {
      if (!panel.childNodes.length) {
        panel.appendChild(h('div', { class: 'muted small', style: 'margin:8px 0' },
          '封茗囧菌数据汇总库 / 直播记录 / AI 摘要'));
        panel.appendChild(h('div', { class: 'toolbar' }, query, search));
        panel.appendChild(rows);
        panel.appendChild(message);
        panel.appendChild(h('div', { class: 'muted small' }, '原 AI 摘要'));
        panel.appendChild(oldValue);
        panel.appendChild(h('div', { class: 'muted small' }, '本次写入'));
        panel.appendChild(newValue);
        panel.appendChild(apply);
        panel.appendChild(jobHost);
      }
      prepare();
    });
    search.addEventListener('click', prepare);
    rows.addEventListener('change', sync);
    apply.addEventListener('click', function () {
      var row = selectedRow();
      if (apply.disabled || !row || !preview) return;
      if (!window.confirm('确认替换直播记录的 AI 摘要\n\n'
          + recordLabel(row) + '\n\n请核对上方原值与本次总结，确认后写入。')) return;
      var payload = { preview_id: preview.preview_id, record_id: row.record_id,
        confirmed: true };
      submittedOldValue = row.old_value || '（空）';
      preview = null;
      setBusy(true);
      message.textContent = '正在写入并读回核对…';
      sync();
      post('/api/tools/livestream-summary/tcdoc/apply', payload).then(function (result) {
        watchJob(jobHost, result.job, function (job) {
          var outcome = job.result || {};
          message.textContent = outcome.summary || (outcome.verified
            ? 'AI 摘要已写入并读回确认' : '结果未确认，请先核对腾讯文档。');
          toast(message.textContent, outcome.verified ? 'success' : 'warning');
        }, { indeterminate: true,
          onSettled: function (job) {
            setBusy(false);
            if (job.status === 'error') {
              message.textContent = '写入未完成：' + job.error + '。请核对后重新匹配。';
            }
            sync();
          },
          onPollError: function (_error, retry) {
            message.textContent = '正在恢复任务状态查询，请勿重复提交。';
            setTimeout(retry, 1400);
          }
        });
      }).catch(function () {
        setBusy(false);
        message.textContent = '提交状态未确认，请先核对腾讯文档，再重新匹配。';
        sync();
      });
    });
    return wrapper;
  }

  function renderLivestreamSummary(root) {
    var generation = ++summaryRenderGeneration;
    var handoff = state.summaryHandoff;
    var expectedHandoff = handoff;
    function isCurrentSummary() {
      return generation === summaryRenderGeneration
        && state.route === 'livestream_summary'
        && state.summaryHandoff === expectedHandoff;
    }
    var overviewRequest = handoff
      ? post('/api/tools/livestream-summary/sources', {
        rels: handoff.rels || (handoff.rel ? [handoff.rel] : [])
      }) : api('/api/livestream-summary');
    setLoading(root, '正在读取转录文件与总结设置…');
    overviewRequest.then(function (data) {
      if (!isCurrentSummary()) return;
      root.replaceChildren();
      var settings = data.settings || {};
      var groups = data.groups || [];
      var saved = data.saved || [];
      state.summaryHandoff = null;
      expectedHandoff = null;
      var handoffReady = false;

      var fileSelect = h('select', { class: 'select grow', 'aria-label': '选择直播日期组',
        style: 'flex:1 1 220px;min-width:0;max-width:100%;box-sizing:border-box' });
      var sourceHost = h('div', { style: 'margin-top:8px;min-width:0;overflow-wrap:anywhere' });
      function selectedGroup() {
        return groups.find(function (item) { return item.key === fileSelect.value; });
      }
      function drawSources() {
        var group = selectedGroup();
        sourceHost.replaceChildren();
        if (!group) {
          sourceHost.appendChild(h('div', { class: 'muted small' },
            groups.length ? '请选择本次要总结的直播日期组。' : '没有可用的转录来源。'));
          return;
        }
        sourceHost.appendChild(h('div', { class: 'muted small' },
          (group.label || group.source_name) + ' · 按下列顺序完整合并后总结'));
        var sourceList = h('ol', { class: 'small', style: 'margin:6px 0;padding-left:22px' });
        (group.sources || []).forEach(function (item) {
          sourceList.appendChild(h('li', { style: 'padding:2px 0' },
            item.rel + ' · ' + (item.chars || 0) + ' 字'));
        });
        sourceHost.appendChild(sourceList);
        if (group.excluded && group.excluded.length) {
          sourceHost.appendChild(h('div', { class: 'muted small' }, '已排除的重复或空转录'));
          var excluded = h('ul', { class: 'muted small', style: 'margin:6px 0;padding-left:22px' });
          group.excluded.forEach(function (item) {
            excluded.appendChild(h('li', { style: 'padding:2px 0' }, item.rel + ' · ' + item.reason));
          });
          sourceHost.appendChild(excluded);
        }
      }
      if (!groups.length) {
        fileSelect.appendChild(h('option', { value: '' },
          data.work_dir_set ? '工作文件夹内没有转录文件（TXT / SRT）'
            : '未设置工作文件夹'));
        fileSelect.disabled = true;
      } else {
        if (handoff && groups.length > 1) {
          fileSelect.appendChild(h('option', { value: '' }, '本批含多个日期，请选择直播日期组'));
        }
        groups.forEach(function (item) {
          fileSelect.appendChild(h('option', { value: item.key }, item.label || item.source_name));
        });
        if (handoff) {
          handoffReady = groups.length > 0;
          fileSelect.value = groups.length === 1 ? groups[0].key : '';
        }
      }
      drawSources();
      var modeSel = h('select', { class: 'select' },
        h('option', { value: 'ai' }, '模型接口'),
        h('option', { value: 'local' }, '本地模型（CPU / GPU）'),
        h('option', { value: 'rule' }, '本地规则保底'));
      modeSel.value = ['ai', 'local', 'rule'].indexOf(settings.mode) >= 0
        ? settings.mode : 'ai';
      var startBtn = h('button', { class: 'btn primary', type: 'button' },
        '开始总结');
      var statusText = h('span', { class: 'muted small' }, '空闲');
      var jobHost = h('div');
      var resultHost = h('div');
      var running = false;
      var fetchingModels = false;
      var forwardJobs = 0;
      var savedLoadSeq = 0;
      var summaryStartedAt = null;
      var summaryTimer = null;
      var summaryStatus = '空闲';
      var operationStorageKey = 'fmjj.livestream-summary.operation';
      var activeOperation = null;
      var selectedConversationId = '';
      var selectedConversation = null;
      var historySelectionVersion = 0;
      var historyLoadVersion = 0;
      var conversationDrafts = Object.create(null);

      function rememberOperation(operation) {
        activeOperation = operation;
        try {
          sessionStorage.setItem(operationStorageKey, JSON.stringify({
            job: operation.job, kind: operation.kind,
            conversation_id: operation.conversation_id || '', created: operation.created
          }));
        } catch (_error) { /* 浏览器禁用存储时仍可在本页等待。 */ }
      }
      function forgetOperation(jobId) {
        if (activeOperation && activeOperation.job === jobId) activeOperation = null;
        try {
          var stored = JSON.parse(sessionStorage.getItem(operationStorageKey) || 'null');
          if (stored && stored.job === jobId) sessionStorage.removeItem(operationStorageKey);
        } catch (_error) { /* 不影响任务结果。 */ }
      }

      function summaryForward(text, sourceName) {
        return createSummaryTcdocForward(text, sourceName, function (busy) {
          forwardJobs = Math.max(0, forwardJobs + (busy ? 1 : -1));
          if (busy) savedLoadSeq += 1;
          syncMode();
        });
      }

      function renderSummaryStatus() {
        if (summaryStartedAt === null) {
          statusText.textContent = summaryStatus;
          return;
        }
        var seconds = Math.max(0, Math.floor((Date.now() - summaryStartedAt) / 1000));
        var minutes = Math.floor(seconds / 60);
        var elapsed = String(minutes % 60).padStart(2, '0') + ':'
          + String(seconds % 60).padStart(2, '0');
        if (minutes >= 60) elapsed = String(Math.floor(minutes / 60)).padStart(2, '0') + ':' + elapsed;
        statusText.textContent = summaryStatus + ' · 已用 ' + elapsed;
      }
      function stopSummaryClock(message) {
        if (summaryTimer !== null) clearInterval(summaryTimer);
        summaryTimer = null;
        if (message) summaryStatus = message;
        renderSummaryStatus();
      }
      function startSummaryClock(message) {
        stopSummaryClock();
        summaryStartedAt = Date.now();
        summaryStatus = message;
        renderSummaryStatus();
        summaryTimer = setInterval(function () {
          if (!statusText.isConnected) {
            clearInterval(summaryTimer);
            summaryTimer = null;
            return;
          }
          renderSummaryStatus();
        }, 1000);
      }

      function attachSummaryJob(operation) {
        running = true;
        rememberOperation(operation);
        startBtn.textContent = '总结中…';
        startSummaryClock('总结中…');
        if (operation.created) summaryStartedAt = Number(operation.created) * 1000;
        syncMode();
        watchJob(jobHost, operation.job, function (job) {
          var outcome = job.result || {};
          stopSummaryClock(outcome.summary || '已完成');
          toast(outcome.summary || '总结完成',
            outcome.export_error || (outcome.problems && outcome.problems.length) ? 'warning' : 'success');
          var stats = outcome.stats || {};
          var info = h('div', { class: 'muted small', style: 'margin:8px 0' });
          info.textContent = [outcome.name,
            stats.input_mode === 'full_text' ? '全文总结' : '',
            stats.requests ? stats.requests + ' 次请求' : '',
            stats.chars ? stats.chars + ' 字' : '',
            stats.date ? '日期 ' + stats.date : ''].filter(Boolean).join(' · ');
          resultHost.replaceChildren(h('div', { class: 'card' },
            h('div', { class: 'row-title', style: 'margin-bottom:6px' }, '总结结果'), info,
            h('pre', { class: 'log-box', style: 'max-height:420px' }, outcome.text || ''),
            outcome.export_error ? h('div', { class: 'badge warn' },
              '会话已保存，TXT 导出失败。可在历史会话中查看完整内容。') : null,
            (outcome.problems && outcome.problems.length)
              ? h('div', { class: 'muted small', style: 'margin-top:6px;color:var(--danger)' },
                '格式校验：' + outcome.problems.join('；')) : null,
            (String(outcome.text || '').trim() && !(outcome.problems && outcome.problems.length))
              ? summaryForward(outcome.text, outcome.source_name || outcome.name) : null));
          refreshHistory().then(function () {
            if (historyCard.isConnected && outcome.conversation_id
                && (operation.selectionVersion === undefined
                  || operation.selectionVersion === historySelectionVersion)) {
              loadConversation(outcome.conversation_id);
            }
          });
          refreshSaved();
        }, {
          cancelable: true, indeterminate: true, preserveCancelledProgress: true,
          preserveErrorProgress: true, clearPollErrorOnSuccess: true,
          onSettled: function (job) {
            forgetOperation(operation.job);
            running = false;
            startBtn.textContent = '开始总结';
            syncMode();
            if (job.status === 'error') {
              stopSummaryClock('失败');
              toast('总结失败：' + (job.error || '未知错误'), 'error');
            } else if (job.status === 'cancelled') stopSummaryClock('已取消');
          },
          onPollError: function (error, retry) {
            if (/任务不存在/.test(error.message || '')) {
              forgetOperation(operation.job);
              running = false;
              startBtn.textContent = '开始总结';
              stopSummaryClock('任务记录已失效，请查看历史会话');
              syncMode();
              refreshHistory();
            } else setTimeout(retry, 1400);
          }
        });
      }

      startBtn.addEventListener('click', function () {
        if (!isCurrentSummary() || running || fetchingModels || forwardJobs) return;
        var group = selectedGroup();
        if (!group) {
          toast('请先选择直播日期组', 'warning');
          return;
        }
        var request = { rels: (group.input_rels || []).slice(), mode: modeSel.value,
          selection_mode: group.selection_mode, expected_key: group.key,
          expected_fingerprint: group.fingerprint };
        var requestedSelectionVersion = historySelectionVersion;
        running = true;
        syncMode();
        startBtn.disabled = true;
        startBtn.textContent = '总结中…';
        startSummaryClock(request.mode === 'rule'
          ? '本地规则总结中…' : '全文总结中…');
        resultHost.replaceChildren();
        modeSel.disabled = true;
        saveBtn.disabled = true;
        testBtn.disabled = true;
        localForm.setDisabled(true);
        persistSettings().then(function () {
          if (!isCurrentSummary()) return null;
          return post('/api/tools/livestream-summary/run', request);
        }).then(function (result) {
          if (!result) return;
          attachSummaryJob({job: result.job, kind: 'livestream_summary',
            created: Date.now() / 1000, selectionVersion: requestedSelectionVersion});
        }).catch(function (error) {
          running = false;
          startBtn.disabled = false;
          startBtn.textContent = '开始总结';
          stopSummaryClock('失败');
          modeSel.disabled = false;
          saveBtn.disabled = false;
          syncMode();
          toast('总结失败：' + error.message, 'error');
        });
      });

      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '直播日期组'), fileSelect,
          h('span', { class: 'muted small' }, '模式'), modeSel,
          startBtn, statusText),
        h('div', { class: 'muted small', style: 'margin-top:6px' },
          (data.work_dir_set ? '已配置工作目录' : '未配置工作目录')
          + ' · 每次总结新建会话，并另存 TXT；同名结果自动编号。'),
        h('div', { class: 'muted small', style: 'margin-top:6px' },
          '历史会话保留原文、初次总结与后续问答，可选择后继续聊天。'),
        sourceHost, jobHost, resultHost));

      var baseInput = h('input', {
        class: 'input', type: 'text', value: settings.base_url || '',
        placeholder: 'https://api.openai.com/v1'
      });
      var apiFormatSelect = h('select', { class: 'select' });
      (settings.api_formats || []).forEach(function (format) {
        apiFormatSelect.appendChild(h('option', { value: format.value }, format.label));
      });
      apiFormatSelect.value = settings.api_format || 'chat_completions';
      var previousApiFormat = apiFormatSelect.value;
      function syncApiFormat(updateDefault) {
        var defaults = settings.default_base_urls || {};
        var previousDefault = String(defaults[previousApiFormat] || '').replace(/\/+$/, '');
        var nextDefault = defaults[apiFormatSelect.value] || settings.default_base_url || '';
        var currentBase = baseInput.value.trim().replace(/\/+$/, '');
        var currentRoot = currentBase.toLowerCase();
        ['/chat/completions', '/responses', '/v1/messages', '/messages']
          .some(function (suffix) {
            if (!currentRoot.endsWith(suffix)) return false;
            currentRoot = currentRoot.slice(0, -suffix.length).replace(/\/+$/, '');
            return true;
          });
        if (updateDefault && (currentBase === previousDefault
            || currentRoot === previousDefault.toLowerCase())) {
          baseInput.value = nextDefault;
        }
        if (nextDefault) baseInput.placeholder = nextDefault;
        previousApiFormat = apiFormatSelect.value;
      }
      syncApiFormat(false);
      apiFormatSelect.addEventListener('change', function () { syncApiFormat(true); });
      var modelInput = h('input', {
        class: 'input grow', type: 'text', value: settings.model || '',
        autocomplete: 'off', placeholder: '未显示在列表中时，可手动输入模型名称'
      });
      var modelSelect = h('select', { class: 'select grow',
        'aria-label': '选择服务商模型' });
      modelSelect.appendChild(h('option', { value: '', selected: true },
        '点击“获取模型”读取列表'));
      var modelIds = new Set();
      var modelStatus = h('div', { class: 'muted small', role: 'status',
        'aria-live': 'polite', style: 'margin-top:6px' },
        '获取后可展开列表查看并选择；在名称框输入关键词可筛选，也可手动填写。');
      var modelJobHost = h('div');
      var fetchModelsBtn = h('button', { class: 'btn', type: 'button' }, '获取模型');
      var modelField = h('label', null,
        h('span', { class: 'muted small' }, '模型名称'),
        h('div', { class: 'toolbar', style: 'margin-bottom:0' },
          modelSelect, fetchModelsBtn),
        modelInput);
      var keyInput = h('input', {
        class: 'input', type: 'password',
        placeholder: settings.has_key ? '已保存（留空不修改）' : 'API Key'
      });
      var saveBtn = h('button', { class: 'btn', type: 'button' }, '保存设置');
      var testBtn = h('button', { class: 'btn', type: 'button' }, '测试连接');
      var settingsHost = h('div', { class: 'muted small',
        style: 'margin-top:8px' }, settings.has_key
        ? 'API Key 已保存（本机加密，不回显）。' : '尚未保存 API Key。');
      var localForm = window.FMJJLocalLLM.createOptionsForm(
        h, data.local_fields || [], settings.local || {}, data.local_runtime || {});
      var localBox = h('div', { style: 'margin-top:12px' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '本地推理配置'),
        localForm.element,
        h('div', { class: 'muted small', style: 'margin-top:8px' },
          '模块和模型请在全局设置准备；CPU 线程填 0 为自动，GPU 层数仅在 GPU 模式生效。'));
      var cloudFields = h('div', { class: 'form-grid',
        style: 'min-width:0;grid-template-columns:repeat(auto-fill,minmax(min(210px,100%),1fr))' },
        h('label', null, h('span', { class: 'muted small' }, '接口格式'), apiFormatSelect),
        h('label', null, h('span', { class: 'muted small' }, '接口地址'), baseInput),
        modelField,
        h('label', null, h('span', { class: 'muted small' }, 'API Key'), keyInput));
      var cloudConfig = h('div', null, cloudFields, modelStatus, modelJobHost);

      function clearModelOptions(message) {
        modelIds = new Set();
        modelSelect.replaceChildren(h('option', { value: '', selected: true },
          '点击“获取模型”读取列表'));
        modelStatus.textContent = message;
      }
      function syncModelOptions(models) {
        var selected = modelInput.value.trim();
        var ids = Array.isArray(models) ? models : [];
        var seen = new Set();
        modelSelect.replaceChildren(h('option', { value: '' }, '请选择模型'));
        ids.forEach(function (id) {
          id = String(id || '').trim();
          if (!id || seen.has(id)) return;
          seen.add(id);
          modelSelect.appendChild(h('option', { value: id }, id));
        });
        if (selected && !seen.has(selected)) {
          modelSelect.insertBefore(h('option', { value: selected },
            selected + '（当前设置）'), modelSelect.firstChild.nextSibling);
        }
        modelIds = seen;
        modelSelect.value = selected || '';
      }
      function filterModelOptions(query) {
        var needle = String(query || '').trim().toLowerCase();
        var selected = modelSelect.value;
        var matches = Array.from(modelIds).filter(function (id) {
          return !needle || id.toLowerCase().includes(needle);
        });
        modelSelect.replaceChildren(h('option', { value: '' },
          matches.length ? '请选择模型' : '没有匹配模型'));
        matches.forEach(function (id) {
          modelSelect.appendChild(h('option', { value: id }, id));
        });
        modelSelect.value = matches.indexOf(selected) >= 0 ? selected : '';
      }
      modelSelect.addEventListener('change', function () {
        if (modelSelect.value) modelInput.value = modelSelect.value;
      });
      modelInput.addEventListener('input', function () {
        modelSelect.value = modelIds.has(modelInput.value.trim())
          ? modelInput.value.trim() : '';
        filterModelOptions(modelInput.value);
      });
      baseInput.addEventListener('input', function () {
        clearModelOptions('接口地址已更改，请重新获取模型列表。');
      });
      apiFormatSelect.addEventListener('change', function () {
        clearModelOptions('接口格式已更改，请重新获取模型列表。');
      });

      function persistSettings() {
        return post('/api/tools/livestream-summary/settings', {
          base_url: baseInput.value, api_format: apiFormatSelect.value,
          model: modelInput.value,
          mode: modeSel.value, api_key: modeSel.value === 'ai' ? keyInput.value : '',
          local: localForm.read()
        }).then(function (result) {
          keyInput.value = '';
          settingsHost.textContent = result.summary;
          return result;
        });
      }
      function syncMode() {
        var locked = running || fetchingModels || forwardJobs > 0;
        fileSelect.disabled = locked || !groups.length;
        cloudConfig.hidden = modeSel.value !== 'ai';
        cloudConfig.classList.toggle('hidden', modeSel.value !== 'ai');
        [apiFormatSelect, baseInput, modelSelect, modelInput, keyInput].forEach(function (input) {
          input.disabled = modeSel.value !== 'ai' || locked;
        });
        fetchModelsBtn.disabled = modeSel.value !== 'ai' || locked;
        localBox.hidden = modeSel.value !== 'local';
        localBox.classList.toggle('hidden', modeSel.value !== 'local');
        localForm.setDisabled(modeSel.value !== 'local' || locked);
        testBtn.disabled = modeSel.value === 'rule' || locked;
        saveBtn.disabled = locked;
        modeSel.disabled = locked;
        startBtn.disabled = locked || !selectedGroup();
        savedSelect.disabled = forwardJobs > 0 || !saved.length;
        updateChatControls();
      }
      modeSel.addEventListener('change', syncMode);
      fileSelect.addEventListener('change', function () { drawSources(); syncMode(); });

      fetchModelsBtn.addEventListener('click', function () {
        if (running || fetchingModels || forwardJobs) return;
        fetchingModels = true;
        fetchModelsBtn.textContent = '获取中…';
        modelStatus.textContent = '正在获取模型列表…';
        syncMode();
        post('/api/tools/livestream-summary/models', {
          base_url: baseInput.value,
          api_format: apiFormatSelect.value,
          api_key: keyInput.value
        }).then(function (result) {
          watchJob(modelJobHost, result.job, function (job) {
            var outcome = job.result || {};
            var models = outcome.models || [];
            syncModelOptions(models);
            modelStatus.textContent = models.length
              ? '已获取 ' + models.length + ' 个模型，可在输入框中筛选并选择。'
                + (outcome.truncated ? ' 当前列表可能不完整。' : '')
              : '接口未返回模型 ID；仍可手动输入模型名称。';
          }, { cancelable: true, indeterminate: true,
            onSettled: function (job) {
              fetchingModels = false;
              fetchModelsBtn.textContent = '获取模型';
              if (job.status === 'error') {
                modelStatus.textContent = '获取失败：' + (job.error || '请检查接口设置。');
              } else if (job.status === 'cancelled') {
                modelStatus.textContent = '已取消获取模型列表。';
              }
              syncMode();
            }
          });
        }).catch(function () {
          fetchingModels = false;
          fetchModelsBtn.textContent = '获取模型';
          modelStatus.textContent = '获取模型列表失败，请检查接口地址与设置。';
          syncMode();
        });
      });

      saveBtn.addEventListener('click', function () {
        saveBtn.disabled = true;
        persistSettings().then(function (result) {
          toast(result.summary, 'success');
        }).catch(function (error) {
          toast('保存失败：' + error.message, 'error');
        }).then(function () { saveBtn.disabled = false; });
      });

      testBtn.addEventListener('click', function () {
        if (running || fetchingModels || forwardJobs) return;
        running = true;
        startBtn.disabled = true;
        modeSel.disabled = true;
        saveBtn.disabled = true;
        testBtn.disabled = true;
        testBtn.textContent = '测试中…';
        localForm.setDisabled(true);
        persistSettings().then(function () {
          return post('/api/tools/livestream-summary/test', {});
        }).then(function (result) {
          watchJob(jobHost, result.job, function (job) {
            var outcome = job.result || {};
            toast(outcome.summary || outcome.message, 'success');
            settingsHost.textContent = outcome.message || outcome.summary;
          }, { cancelable: true, indeterminate: true,
            onSettled: function (job) {
              running = false;
              startBtn.disabled = false;
              modeSel.disabled = false;
              saveBtn.disabled = false;
              testBtn.textContent = '测试连接';
              syncMode();
              if (job.status === 'error') settingsHost.textContent = '连接失败：' + job.error;
              if (job.status === 'cancelled') settingsHost.textContent = '已取消';
            }
          });
        }).catch(function (error) {
          running = false;
          startBtn.disabled = false;
          modeSel.disabled = false;
          saveBtn.disabled = false;
          settingsHost.textContent = '连接失败：' + error.message;
          toast('连接失败：' + error.message, 'error');
          testBtn.textContent = '测试连接';
          syncMode();
        });
      });

      function kv(label, value) {
        return h('div', { class: 'kv' },
          h('span', { class: 'muted' }, label),
          h('span', { class: 'ellipsis', title: String(value) }, value));
      }

      var savedHost = h('div');
      var savedSelect = h('select', { class: 'select grow',
        style: 'min-width:0;max-width:100%;box-sizing:border-box' });
      if (!saved.length) {
        savedSelect.appendChild(h('option', { value: '' }, '暂无已保存总结'));
        savedSelect.disabled = true;
      } else {
        saved.forEach(function (item) {
          savedSelect.appendChild(h('option', { value: item.name },
            item.name + '（' + item.mtime + '）'));
        });
      }

      var historyOffset = 0;
      var historyLimit = 20;
      var historyTotal = 0;
      var historyQuery = '';
      var historyListVersion = 0;
      var historySearch = h('input', { class: 'input grow', type: 'search',
        placeholder: '搜索会话标题、转录文件名', maxlength: 300,
        'aria-label': '搜索历史会话' });
      var historySearchBtn = h('button', { class: 'btn', type: 'button' }, '搜索');
      var historyReload = h('button', { class: 'btn', type: 'button' }, '刷新历史');
      var historySelect = h('select', { class: 'select grow',
        'aria-label': '选择历史会话' });
      var historyPrev = h('button', { class: 'btn', type: 'button' }, '上一页');
      var historyNext = h('button', { class: 'btn', type: 'button' }, '下一页');
      var historyCount = h('span', { class: 'muted small', role: 'status',
        'aria-live': 'polite' });
      var historyMeta = h('div', { class: 'muted small', style: 'margin:8px 0' });
      var historyContent = h('div', { class: 'muted small' },
        '选择一次历史会话，即可查看原文、初次总结和后续问答。');
      var chatInput = h('textarea', { class: 'input', rows: 4, maxlength: 100000,
        style: 'width:100%;resize:vertical', placeholder: '针对这次直播继续提问…',
        'aria-label': '续聊内容' });
      var chatSend = h('button', { class: 'btn primary', type: 'button' }, '发送续聊');
      var chatHint = h('span', { class: 'muted small', role: 'status', 'aria-live': 'polite' });
      var chatJobHost = h('div');
      var historyCard = h('section', { class: 'card', style: 'margin-bottom:12px',
        'aria-label': '历史会话与续聊' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '历史会话与续聊'),
        h('div', { class: 'toolbar' }, historySearch, historySearchBtn, historyReload),
        h('div', { class: 'toolbar' }, historySelect, historyPrev, historyNext, historyCount),
        historyMeta, historyContent,
        h('div', { style: 'margin-top:12px' }, chatInput),
        h('div', { class: 'toolbar', style: 'margin-top:8px' }, chatSend, chatHint), chatJobHost);

      function updateChatControls() {
        if (!chatSend) return;
        chatSend.disabled = !selectedConversation || running || fetchingModels || forwardJobs > 0
          || modeSel.value === 'rule' || !chatInput.value.trim();
        chatHint.textContent = running || forwardJobs > 0 ? '任务运行中；可浏览历史，草稿会保留在当前页面。'
          : !selectedConversation ? '请先选择历史会话。'
          : modeSel.value === 'rule' ? '继续聊天请选择“模型接口”或“本地模型”。'
          : '使用当前模型设置，提交本次原文和完整问答上下文。';
      }
      function saveConversationDraft() {
        if (selectedConversationId) conversationDrafts[selectedConversationId] = chatInput.value;
      }
      chatInput.addEventListener('input', function () {
        saveConversationDraft();
        updateChatControls();
      });
      function selectHistoryOption(id, title) {
        if (!Array.from(historySelect.options).some(function (option) { return option.value === id; })) {
          historySelect.appendChild(h('option', { value: id }, title || '当前会话'));
        }
        historySelect.value = id;
      }
      function renderConversation(detail) {
        historyMeta.textContent = [detail.title, detail.source_name,
          '创建 ' + (detail.created_at || ''), '更新 ' + (detail.updated_at || '')]
          .filter(Boolean).join(' · ');
        var source = h('details', { style: 'margin:8px 0' },
          h('summary', null, '查看原始转录'),
          h('pre', { class: 'log-box', style: 'max-height:420px' }, detail.transcript || ''));
        var content = [source, h('div', { class: 'row-title', style: 'margin:12px 0 6px' }, '初次总结'),
          h('pre', { class: 'log-box', style: 'max-height:420px' }, detail.summary || '')];
        var followups = (detail.messages || []).filter(function (message, index) {
          return message.kind ? message.kind === 'followup' : index >= 2;
        });
        if (!followups.length) content.push(h('div', { class: 'muted small', style: 'margin-top:8px' },
          '这次会话还没有后续问答。'));
        followups.forEach(function (message) {
          content.push(h('div', { style: 'margin-top:12px' },
            h('div', { class: 'row-title', style: 'margin-bottom:6px' },
              (message.role === 'user' ? '你' : '助手') +
              (message.created_at ? ' · ' + message.created_at : '')),
            h('pre', { class: 'log-box', style: 'max-height:420px' }, message.content || '')));
        });
        if (detail.export_error) content.unshift(h('div', { class: 'badge warn' },
          '会话已保存；TXT 导出失败，完整内容可在此查看。'));
        historyContent.replaceChildren.apply(historyContent, content);
      }
      function loadConversation(id) {
        saveConversationDraft();
        selectedConversationId = String(id || '');
        selectedConversation = null;
        historySelectionVersion += 1;
        var requestVersion = ++historyLoadVersion;
        chatInput.value = conversationDrafts[selectedConversationId] || '';
        historyMeta.textContent = '';
        updateChatControls();
        if (!selectedConversationId) {
          historyContent.replaceChildren(h('span', null, '请选择历史会话。'));
          return Promise.resolve();
        }
        selectHistoryOption(selectedConversationId);
        setLoading(historyContent, '正在读取完整会话…');
        return api('/api/livestream-summary/conversation?id=' + encodeURIComponent(selectedConversationId))
          .then(function (detail) {
            if (requestVersion !== historyLoadVersion || !historyCard.isConnected) return;
            selectedConversation = detail;
            selectHistoryOption(detail.id, detail.title);
            renderConversation(detail);
            updateChatControls();
          }).catch(function (error) {
            if (requestVersion !== historyLoadVersion || !historyCard.isConnected) return;
            setError(historyContent, error, function () { loadConversation(selectedConversationId); });
            updateChatControls();
          });
      }
      function refreshHistory() {
        var requestVersion = ++historyListVersion;
        historyCount.textContent = '读取中…';
        return api('/api/livestream-summary/conversations?q=' + encodeURIComponent(historyQuery)
          + '&offset=' + historyOffset + '&limit=' + historyLimit).then(function (result) {
          if (requestVersion !== historyListVersion || !historyCard.isConnected) return;
          var items = result.items || [];
          historyTotal = Number(result.total) || 0;
          if (!items.length && historyOffset > 0) {
            historyOffset = Math.max(0, historyOffset - historyLimit);
            return refreshHistory();
          }
          historySelect.replaceChildren(h('option', { value: '' },
            items.length ? '请选择历史会话' : historyQuery ? '没有匹配会话' : '暂无历史会话'));
          items.forEach(function (item) {
            historySelect.appendChild(h('option', { value: item.id },
              (item.title || item.source_name || '直播总结') + '（' + (item.updated_at || item.created_at || '') + '）'));
          });
          if (selectedConversationId) selectHistoryOption(selectedConversationId,
            selectedConversation ? selectedConversation.title : '当前会话');
          historyPrev.disabled = historyOffset === 0;
          historyNext.disabled = historyOffset + historyLimit >= historyTotal;
          historyCount.textContent = historyTotal ? '第 ' + (Math.floor(historyOffset / historyLimit) + 1)
            + ' 页 · 共 ' + historyTotal + ' 次会话' : '共 0 次会话';
          return result;
        }).catch(function (error) {
          if (requestVersion === historyListVersion) historyCount.textContent = '历史读取失败：' + error.message;
        });
      }
      function searchHistory() {
        historyQuery = historySearch.value.trim();
        historyOffset = 0;
        refreshHistory();
      }
      historySelect.addEventListener('change', function () { loadConversation(historySelect.value); });
      historySearchBtn.addEventListener('click', searchHistory);
      historySearch.addEventListener('keydown', function (event) {
        if (event.key === 'Enter') { event.preventDefault(); searchHistory(); }
      });
      historyReload.addEventListener('click', function () {
        refreshHistory();
        if (selectedConversationId) loadConversation(selectedConversationId);
      });
      historyPrev.addEventListener('click', function () {
        historyOffset = Math.max(0, historyOffset - historyLimit); refreshHistory();
      });
      historyNext.addEventListener('click', function () {
        if (historyOffset + historyLimit < historyTotal) { historyOffset += historyLimit; refreshHistory(); }
      });
      function attachChatJob(operation, submittedText) {
        running = true;
        rememberOperation(operation);
        chatSend.textContent = '续聊中…';
        syncMode();
        watchJob(chatJobHost, operation.job, function (job) {
          var id = operation.conversation_id;
          if (submittedText !== undefined && conversationDrafts[id] === submittedText) {
            conversationDrafts[id] = '';
            if (selectedConversationId === id && chatInput.value === submittedText) chatInput.value = '';
          }
          toast((job.result || {}).summary || '续聊完成，问答已保存', 'success');
          if (selectedConversationId === id) loadConversation(id);
          refreshHistory();
        }, { cancelable: true, indeterminate: true, preserveCancelledProgress: true,
          preserveErrorProgress: true, clearPollErrorOnSuccess: true,
          onSettled: function (job) {
            forgetOperation(operation.job);
            running = false;
            chatSend.textContent = '发送续聊';
            syncMode();
            if (job.status === 'error') {
              toast('续聊失败，草稿已保留：' + (job.error || '未知错误'), 'error');
              if (selectedConversationId === operation.conversation_id) loadConversation(selectedConversationId);
            } else if (job.status === 'cancelled') toast('已取消续聊，草稿已保留。', 'warning');
          },
          onPollError: function (error, retry) {
            if (/任务不存在/.test(error.message || '')) {
              forgetOperation(operation.job);
              running = false;
              chatSend.textContent = '发送续聊';
              syncMode();
              refreshHistory();
              if (selectedConversationId) loadConversation(selectedConversationId);
            } else setTimeout(retry, 1400);
          }
        });
      }
      chatSend.addEventListener('click', function () {
        if (running || fetchingModels || forwardJobs || !selectedConversation || !chatInput.value.trim()) return;
        if (modeSel.value === 'rule') { toast('继续聊天请选择模型接口或本地模型。', 'warning'); return; }
        saveConversationDraft();
        var id = selectedConversationId;
        var revision = selectedConversation.revision;
        var submittedText = chatInput.value;
        running = true;
        syncMode();
        persistSettings().then(function () {
          return post('/api/tools/livestream-summary/chat', {conversation_id: id,
            revision: revision, text: submittedText, mode: modeSel.value});
        }).then(function (result) {
          attachChatJob({job: result.job, kind: 'livestream_summary_chat',
            conversation_id: id, created: Date.now() / 1000}, submittedText);
        }).catch(function (error) {
          running = false;
          syncMode();
          toast('续聊未启动，草稿已保留：' + error.message, 'error');
        });
      });
      function refreshSaved() {
        return api('/api/livestream-summary').then(function (latest) {
          if (!historyCard.isConnected) return;
          var previousName = savedSelect.value;
          saved = latest.saved || [];
          savedSelect.replaceChildren();
          savedSelect.disabled = forwardJobs > 0 || !saved.length;
          if (!saved.length) savedSelect.appendChild(h('option', {value: ''}, '暂无已保存总结'));
          saved.forEach(function (item) {
            savedSelect.appendChild(h('option', {value: item.name}, item.name + '（' + item.mtime + '）'));
          });
          if (saved.some(function (item) { return item.name === previousName; })) savedSelect.value = previousName;
        }).catch(function () { /* 会话已保存，旧 TXT 列表可稍后刷新。 */ });
      }

      var grid = h('div', { class: 'grid cols-2', style: 'min-width:0;max-width:100%' });
      grid.appendChild(h('div', { class: 'card', style: 'min-width:0;max-width:100%' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '模型设置'),
        cloudConfig,
        localBox,
        h('div', { class: 'toolbar', style: 'margin-top:8px' },
          saveBtn, testBtn),
        kv('已保存模式', settings.mode === 'rule' ? '本地规则（不调用模型）'
          : settings.mode === 'local' ? '本地模型（CPU / GPU）' : '模型接口'),
        settingsHost));
      syncMode();
      grid.appendChild(h('div', { class: 'card', style: 'min-width:0;max-width:100%' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          'TXT 总结预览'),
        h('div', { class: 'toolbar' }, savedSelect,
          h('span', { class: 'muted small' }, '查看并转发')),
        h('div', { class: 'muted small', style: 'margin-bottom:8px' },
          '旧 TXT 仍可查看；没有原始会话的文件不能恢复续聊。'),
        savedHost));

      function loadSaved(name) {
        if (!name || forwardJobs) return;
        var seq = ++savedLoadSeq;
        setLoading(savedHost, '正在读取总结…');
        api('/api/livestream-summary/saved?name=' + encodeURIComponent(name))
          .then(function (result) {
            if (seq !== savedLoadSeq || forwardJobs) return;
            savedHost.replaceChildren(
              h('div', { class: 'muted small', style: 'margin:8px 0 6px' },
                result.name + ' · ' + fmtNumber(result.text.length) + ' 字'),
              h('pre', {
                class: 'log-box', style: 'max-height:420px'
              }, result.text),
              summaryForward(result.text || '', result.source_name || result.name));
          }).catch(function (error) {
            if (seq !== savedLoadSeq || forwardJobs) return;
            setError(savedHost, error, function () { loadSaved(name); });
          });
      }
      savedSelect.addEventListener('change', function () {
        loadSaved(savedSelect.value);
      });
      root.appendChild(historyCard);
      root.appendChild(grid);
      [apiFormatSelect, baseInput, modelSelect, modelInput, keyInput].forEach(function (control) {
        control.style.minWidth = '0';
        control.style.maxWidth = '100%';
        control.style.boxSizing = 'border-box';
      });
      refreshHistory();
      var storedOperation = null;
      try { storedOperation = JSON.parse(sessionStorage.getItem(operationStorageKey) || 'null'); }
      catch (_error) { /* 忽略无效的浏览器任务标识。 */ }
      var resumedOperation = data.active_job || storedOperation;
      if (resumedOperation && /^[0-9a-f]{12}$/.test(resumedOperation.job || '')) {
        if (resumedOperation.kind === 'livestream_summary_chat') {
          if (resumedOperation.conversation_id) loadConversation(resumedOperation.conversation_id);
          attachChatJob(resumedOperation);
        } else if (resumedOperation.kind === 'livestream_summary') attachSummaryJob(resumedOperation);
      }
      if (savedSelect.value) loadSaved(savedSelect.value);
      if (handoff) {
        if (!handoffReady) {
          summaryStatus = '本次转录文件未出现在工作目录中，请刷新后重新选择。';
          renderSummaryStatus();
          toast(summaryStatus, 'warning');
        } else if (groups.length > 1) {
          summaryStatus = '本批包含多个日期，请选择一组后开始总结；每组包含该日全部交接来源。';
          renderSummaryStatus();
        } else if (modeSel.value === 'rule') {
          summaryStatus = '转录已接入，请选择模型接口或本地模型后开始总结。';
          renderSummaryStatus();
          toast(summaryStatus, 'info');
        } else if (handoff.autoStart && isCurrentSummary() && startBtn.isConnected) {
          startBtn.click();
        }
      }
    }).catch(function (error) {
      if (!isCurrentSummary()) return;
      setError(root, error, function () { renderLivestreamSummary(root); });
    });
  }

  function renderLocalWiki(root) {
    var generation = (root._localwikiGeneration || 0) + 1;
    root._localwikiGeneration = generation;
    function currentWiki() {
      return root.isConnected && state.route === 'localwiki' && root._localwikiGeneration === generation;
    }
    setLoading(root, '正在读取资料站状态…');
    Promise.all([api('/api/localwiki'), api('/api/localwiki/settings')]).then(function (results) {
      if (!currentWiki()) return;
      var data = results[0];
      var wikiSettings = results[1];
      root.replaceChildren();
      var d = data.data || {};
      var service = data.service || {};
      function metric(label, value) {
        return h('div', { class: 'metric' },
          h('div', { class: 'label' }, label),
          h('div', { class: 'value', title: String(value) }, value));
      }
      function num(value) {
        return value == null ? '-' : fmtNumber(value);
      }
      var stats = h('div', { class: 'grid cols-4', style: 'margin-bottom:12px' });
      stats.appendChild(statCard('GitHub 登录',
        data.github.logged_in ? '已登录' : '未登录',
        data.github.logged_in ? '可更新仓库' : '仓库更新需要登录'));
      stats.appendChild(statCard('服务状态',
        service.site_running ? '运行中'
          : (service.api_running ? 'API 运行中' : '未运行'),
        service.url || ('站点端口 ' + (service.site_port || '-'))));
      stats.appendChild(statCard('站点数据',
        d.exists ? '已重建' : '未重建',
        d.exists ? d.mtime : '桌面端重建'));
      stats.appendChild(statCard('本地图片', fmtNumber(d.local_images),
        '优先使用本地图'));
      root.appendChild(stats);

      var wikiJobHost = h('div', { style: 'margin-bottom:12px' });
      var deployBtn = h('button', { class: 'btn primary', type: 'button' },
        '一键更新全部并部署 Wiki 网站');
      var repoSelect = h('select', {
        class: 'select',
        title: '单独更新只同步代码，不构建或启动服务'
      });
      repoSelect.appendChild(h('option', { value: 'all' },
        '全部仓库（' + ((data.repo_options || []).length) + '）'));
      (data.repo_options || []).forEach(function (repo) {
        repoSelect.appendChild(h('option', {
          value: repo.name,
          title: repo.description || ''
        }, repo.label + '（' + repo.name + '）'));
      });
      repoSelect.disabled = !data.github.logged_in;
      var pullBtn = h('button', { class: 'btn', type: 'button' },
        '更新所选仓库');
      pullBtn.disabled = !data.github.logged_in;
      var rebuildBtn = h('button', { class: 'btn', type: 'button' },
        '重建站点数据');
      var buildBtn = h('button', { class: 'btn', type: 'button' }, '构建前端');
      var buildCapability = wikiSettings.build || {};
      buildBtn.disabled = buildCapability.available !== true;
      buildBtn.title = buildCapability.reason || '';
      deployBtn.disabled = !data.github.logged_in || buildCapability.available !== true;
      rebuildBtn.disabled = buildCapability.available !== true;
      deployBtn.title = rebuildBtn.title = buildCapability.reason || '';
      var projectSelect = h('select', {
        class: 'select',
        style: 'min-width:220px',
        title: '选择仅启动小程序、仅启动 Wiki 网站，或同时启动两者'
      });
      (data.project_options || []).forEach(function (project) {
        projectSelect.appendChild(h('option', {
          value: project.value,
          title: project.description || ''
        }, project.label));
      });
      var startProjectBtn = h('button', { class: 'btn', type: 'button' },
        '启动所选项目');
      var startReason = h('div', { class: 'muted small', style: 'margin-bottom:8px;overflow-wrap:anywhere' });
      function syncProjectStart() {
        var capability = (wikiSettings.project_start || {})[projectSelect.value] || {};
        startProjectBtn.disabled = capability.available !== true;
        startProjectBtn.title = capability.reason || '项目启动状态尚未核实，请刷新后重试。';
        startReason.textContent = capability.reason || '项目启动状态尚未核实，请刷新后重试。';
      }
      projectSelect.addEventListener('change', syncProjectStart);
      syncProjectStart();
      var stopBtn = h('button', { class: 'btn', type: 'button' },
        '停止 Wiki 网站 + API');
      var openSiteBtn = h('button', { class: 'btn', type: 'button' },
        '打开 Wiki 网站');
      stopBtn.disabled = !(service.site_running || service.api_running);
      stopBtn.title = stopBtn.disabled ? 'Wiki 网站和 API 当前均未运行' : '';
      openSiteBtn.disabled = !service.site_running;
      openSiteBtn.title = openSiteBtn.disabled ? '请先启动 Wiki 网站' : '';
      var wikiBusy = false;

      var wikiDraft = state.localwiki.draft;
      if (wikiDraft && wikiDraft.revision !== wikiSettings.revision) state.localwiki.checkRequired = true;
      var initialValues = wikiDraft ? wikiDraft.values : wikiSettings.values;
      var apiPortInput = h('input', { class: 'input', type: 'number', min: '1024', max: '65535', step: '1',
        value: String(initialValues.webwiki_backend_port), 'aria-label': 'API 端口', style: 'width:110px' });
      var sitePortInput = h('input', { class: 'input', type: 'number', min: '1024', max: '65535', step: '1',
        value: String(initialValues.webwiki_site_port), 'aria-label': '站点端口', style: 'width:110px' });
      var settingsStatus = h('div', { class: 'small', role: 'status', style: 'margin-top:8px;overflow-wrap:anywhere' });
      var runtimeStatus = h('div', { class: 'muted small', style: 'margin-top:6px;overflow-wrap:anywhere' });
      var savedRootValue = h('span', { class: 'ellipsis',
        style: 'flex:1;min-width:0;text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' });
      var savedPortsValue = h('span');
      var saveSettingsBtn = h('button', { class: 'btn primary', type: 'button' }, '保存端口');
      var checkSettingsBtn = h('button', { class: 'btn', type: 'button' }, '核对已保存设置');
      var settingsSaving = false;
      function inputValues() {
        return { webwiki_backend_port: Number(apiPortInput.value),
          webwiki_site_port: Number(sitePortInput.value) };
      }
      function sameValues(left, right) { return JSON.stringify(left) === JSON.stringify(right); }
      function rememberDraft() {
        var values = inputValues();
        state.localwiki.draft = sameValues(values, wikiSettings.values) ? null
          : { values: values, revision: wikiDraft ? wikiDraft.revision : wikiSettings.revision };
      }
      function settingsMessage(text, failed) {
        settingsStatus.textContent = text;
        settingsStatus.style.color = failed ? 'var(--danger)' : 'var(--text)';
      }
      function syncSettingsControls() {
        [apiPortInput, sitePortInput, checkSettingsBtn].forEach(function (control) {
          control.disabled = settingsSaving || wikiBusy;
        });
        saveSettingsBtn.disabled = settingsSaving || wikiBusy || wikiSettings.busy || state.localwiki.checkRequired;
        saveSettingsBtn.textContent = settingsSaving ? '保存中…' : '保存端口';
        savedRootValue.textContent = wikiSettings.root;
        savedRootValue.title = wikiSettings.root;
        savedPortsValue.textContent = 'API ' + wikiSettings.values.webwiki_backend_port
          + ' / 站点 ' + wikiSettings.values.webwiki_site_port;
        var runtime = wikiSettings.runtime || {};
        runtimeStatus.textContent = (runtime.active ? '网站当前使用：' : '下次启动使用：')
          + (runtime.root || wikiSettings.root) + '；API ' + runtime.api_port + ' / 站点 ' + runtime.site_port
          + (wikiSettings.restart_required ? '。新端口已保存，手动停止并再次启动网站后生效。' : '。');
      }
      [apiPortInput, sitePortInput].forEach(function (control) {
        control.addEventListener('input', rememberDraft);
      });
      [apiPortInput, sitePortInput].forEach(function (control) {
        control.addEventListener('wheel', function () { control.blur(); }, { passive: true });
      });
      saveSettingsBtn.addEventListener('click', function () {
        if (!currentWiki() || settingsSaving || wikiBusy || state.localwiki.checkRequired) return;
        var values = inputValues();
        var invalid = [apiPortInput, sitePortInput].find(function (input) {
          return !/^\d+$/.test(input.value) || Number(input.value) < 1024 || Number(input.value) > 65535;
        });
        if (invalid || values.webwiki_backend_port === values.webwiki_site_port) {
          settingsMessage('端口未保存：请输入 1024–65535 的两个不同整数。', true);
          (invalid || sitePortInput).focus();
          return;
        }
        if (!window.confirm('保存资料站端口？新端口会在手动停止并再次启动网站后生效。')) return;
        rememberDraft();
        var submittedDraft = state.localwiki.draft;
        settingsSaving = true;
        syncSettingsControls();
        post('/api/tools/localwiki/settings', { values: values, revision: wikiSettings.revision, confirmed: true })
          .then(function (result) {
            if (state.localwiki.draft === submittedDraft) state.localwiki.draft = null;
            state.localwiki.checkRequired = false;
            if (!currentWiki()) return;
            wikiSettings = result;
            wikiDraft = null;
            apiPortInput.value = String(result.values.webwiki_backend_port);
            sitePortInput.value = String(result.values.webwiki_site_port);
            settingsMessage(result.summary || '资料站设置已保存。');
          }).catch(function (error) {
            state.localwiki.checkRequired = true;
            if (currentWiki()) settingsMessage('保存结果需要核对：' + error.message
              + '。输入已保留，请先核对已保存设置；不会自动重复保存。', true);
          }).then(function () {
            settingsSaving = false;
            if (currentWiki()) syncSettingsControls();
          });
      });
      checkSettingsBtn.addEventListener('click', function () {
        if (!currentWiki() || settingsSaving || wikiBusy) return;
        settingsSaving = true;
        syncSettingsControls();
        api('/api/localwiki/settings').then(function (result) {
          if (!currentWiki()) return;
          wikiSettings = result;
          wikiDraft = null;
          state.localwiki.checkRequired = false;
          rememberDraft();
          settingsMessage(state.localwiki.draft
            ? '已核对保存值：目录 ' + result.root
              + '；API ' + result.values.webwiki_backend_port + ' / 站点 ' + result.values.webwiki_site_port
              + '。表单内容已保留，请核对差异后再保存。'
            : '已核对：当前表单与已保存设置一致。');
        }).catch(function (error) {
          if (currentWiki()) settingsMessage('核对设置失败：' + error.message + '。请重试核对。', true);
        }).then(function () { settingsSaving = false; if (currentWiki()) syncSettingsControls(); });
      });
      syncSettingsControls();
      if (state.localwiki.checkRequired) settingsMessage('保留了未保存内容；请先核对已保存设置，再决定是否保存。', true);
      else if (wikiSettings.busy) settingsMessage('资料站已有操作进行中；完成后请核对已保存设置，再决定是否保存。');

      function wikiAction(button, url, body, confirmText, extraControls, cancelable) {
        if (!currentWiki() || wikiBusy || settingsSaving) return;
        if (confirmText && !window.confirm(confirmText)) return;
        wikiBusy = true;
        syncSettingsControls();
        var label = button.textContent;
        var controls = [button].concat(extraControls || []);
        controls.forEach(function (control) { control.disabled = true; });
        button.textContent = '执行中…';
        function unlock() {
          controls.forEach(function (control) { control.disabled = false; });
          button.textContent = label;
          syncSettingsControls();
          syncProjectStart();
        }
        post(url, body || {}).then(function (result) {
          if (!currentWiki()) return;
          if (!result || !result.job) {
            toast((result && result.summary) || '已完成', 'success');
            wikiBusy = false;
            unlock();
            renderLocalWiki(root);
            return;
          }
          watchJob(wikiJobHost, result.job, function (job) {
            if (!currentWiki()) return;
            var outcome = job.result || {};
            toast(outcome.summary || '已完成', 'success');
            renderLocalWiki(root);
          }, {
            cancelable: cancelable !== false,
            onSettled: function (job) {
              if (!currentWiki()) return;
              wikiBusy = false;
              unlock();
              if (job.status === 'error') {
                toast('执行失败：' + (job.error || '未知错误'), 'error');
                if (url.indexOf('/projects/start') >= 0) renderLocalWiki(root);
              }
            }
          });
        }).catch(function (error) {
          if (!currentWiki()) return;
          wikiBusy = false;
          unlock();
          toast('执行失败：' + error.message, 'error');
          if (url.indexOf('/projects/start') >= 0) renderLocalWiki(root);
        });
      }

      pullBtn.addEventListener('click', function () {
        var selected = repoSelect.options[repoSelect.selectedIndex];
        var label = selected ? selected.textContent : '所选仓库';
        wikiAction(pullBtn, '/api/tools/localwiki/repositories/pull', {
          repositories: repoSelect.value, confirmed: true
        }, '仅更新“' + label + '”的源码，不会安装依赖、重建数据或启动服务。确认继续？',
        [repoSelect]);
      });
      deployBtn.addEventListener('click', function () {
        var repoLabels = (data.repo_options || []).map(function (repo) {
          return repo.label;
        });
        wikiAction(deployBtn, '/api/tools/localwiki/deploy', { confirmed: true },
          '一键部署会：更新' + (repoLabels.length ? repoLabels.join('、') + ' '
            + repoLabels.length + ' 个仓库' : '全部仓库') + ' → '
          + '安装 Python 与 Node 依赖 → 重建站点数据 → 构建前端 → '
          + '启动 Wiki 网站（网页 + API）。不会打开微信开发者工具、启动小程序后端或发布小程序。'
          + '需要桌面端已登录 GitHub。确认继续？');
      });
      startProjectBtn.addEventListener('click', function () {
        if (((wikiSettings.project_start || {})[projectSelect.value] || {}).available !== true) {
          syncProjectStart();
          return;
        }
        wikiAction(startProjectBtn, '/api/tools/localwiki/projects/start', {
          scope: projectSelect.value
        }, '', [projectSelect], false);
      });
      rebuildBtn.addEventListener('click', function () {
        wikiAction(rebuildBtn, '/api/tools/localwiki/rebuild',
          { confirmed: true },
          '将重新读取本地腾讯文档快照并重建站点数据库、重新构建前端。确认继续？');
      });
      buildBtn.addEventListener('click', function () {
        wikiAction(buildBtn, '/api/tools/localwiki/build',
          { confirmed: true, revision: wikiSettings.revision },
          '仅构建资料站前端，将替换前端构建产物；不会同步资料、更新仓库、安装依赖或重启网站。确认继续？');
      });
      stopBtn.addEventListener('click', function () {
        if (!window.confirm('停止本地站点服务？WebUI 本身不受影响。')) return;
        wikiAction(stopBtn, '/api/tools/localwiki/service/stop', {});
      });
      openSiteBtn.addEventListener('click', function () {
        if (service.url) window.open(service.url, '_blank', 'noopener');
      });

      var repoText = (data.repos || []).map(function (repo) {
        return repo.text;
      }).join('　');
      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '代码与目录'),
        h('div', { class: 'kv' },
          h('span', { class: 'muted' }, '仓库'),
          h('span', { style: 'text-align:right' }, repoText || '-')),
        h('div', { class: 'kv' },
          h('span', { class: 'muted', style: 'flex-shrink:0;white-space:nowrap' }, '已保存目录'), savedRootValue),
        h('div', { class: 'kv' },
          h('span', { class: 'muted', style: 'flex-shrink:0;white-space:nowrap' }, '已保存端口'), savedPortsValue),
        h('div', { style: 'margin-top:10px' },
          h('div', { class: 'toolbar' },
            h('label', null, 'API 端口 ', apiPortInput), h('label', null, '站点端口 ', sitePortInput)),
          runtimeStatus,
          h('div', { class: 'toolbar', style: 'justify-content:flex-end;margin-top:8px' }, checkSettingsBtn, saveSettingsBtn),
          settingsStatus),
        h('div', { class: 'kv' },
          h('span', { class: 'muted' }, '数据量'),
          h('span', null, d.exists
            ? ('歌曲 ' + num(d.songs) + ' / 活动 ' + num(d.events)
              + ' / 周边 ' + num(d.goods) + ' / 动态 ' + num(d.posts)
              + (d.live ? ' / 直播记录 ' + num(d.live) : ''))
            : '-')),
        h('div', { class: 'toolbar', style: 'margin-top:8px' },
          h('span', { class: 'muted small' }, '更新范围'), repoSelect, pullBtn),
        h('div', { class: 'muted small', style: 'margin-bottom:8px' },
          '运行范围：仅微信小程序打开本机开发者工具；仅 Wiki 启动网页和 API；全部执行两项。'
            + '启动项目不会更新仓库或发布小程序。'),
        h('div', { class: 'toolbar', style: 'margin-bottom:8px' },
          h('span', { class: 'muted small' }, '启动范围'), projectSelect, startProjectBtn),
        startReason,
        h('div', { class: 'toolbar' },
          deployBtn, rebuildBtn, buildBtn, stopBtn, openSiteBtn),
        h('div', { class: 'muted small', style: 'margin-top:6px;overflow-wrap:anywhere' }, buildCapability.reason || ''),
        wikiJobHost));

      var analyticsHost=h('div', { 'data-wiki-analytics': '' });
      root.appendChild(analyticsHost);
      window.mountWikiAnalytics(analyticsHost,{h:h,api:api,post:post,
        cycleSort:cycleSort,sortRows:sortRows,columnTools:columnTools,
        current:function(){return analyticsHost.isConnected;}});

      var docs = data.docs || [];
      var docSelect = h('select', { class: 'select grow' });
      docs.forEach(function (doc) {
        docSelect.appendChild(h('option', { value: doc.url || '' },
          doc.name + (doc.url ? '' : '（无链接）')));
      });
      var openDoc = h('button', {
        class: 'btn', type: 'button', disabled: !docs.some(function (doc) {
          return doc.url;
        })
      }, '打开预览');
      openDoc.addEventListener('click', function () {
        if (docSelect.value) {
          window.open(docSelect.value, '_blank', 'noopener');
        }
      });
      root.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '腾讯文档预览'),
        h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '源文档'), docSelect, openDoc),
        h('div', { class: 'muted small', style: 'margin-top:6px' },
          '站点数据来自腾讯文档本地表格；独立构建前端不会重新同步资料。')));
    }).catch(function (error) {
      if (currentWiki()) setError(root, error, function () { renderLocalWiki(root); });
    });
  }

  function openEntryDetail(item) {
      var overlay = h('div', { class: 'preview-overlay' });
      var box = h('div', { class: 'preview-box' });
      var caption = h('div', { class: 'preview-caption' },
        h('span', { class: 'ellipsis' }, item.title || item.file || '条目详情'),
        h('button', { class: 'btn', type: 'button' }, '关闭'));
      var closeBtn = caption.lastChild;
      var body = h('div', {
        class: 'preview-body', style: 'padding:12px 14px'
      }, '正在读取导出文件…');
      box.appendChild(caption);
      box.appendChild(body);
      overlay.appendChild(box);
      document.body.appendChild(overlay);

      function close() { overlay.remove(); }
      closeBtn.addEventListener('click', close);
      overlay.addEventListener('click', function (event) {
        if (event.target === overlay) close();
      });
      document.addEventListener('keydown', function onKey(event) {
        if (event.key === 'Escape') {
          close();
          document.removeEventListener('keydown', onKey);
        }
      });

      api('/api/assets/entry?path=' + encodeURIComponent(item.path))
        .then(function (data) {
          var grid = h('div');
          (data.fields || []).forEach(function (field) {
            grid.appendChild(h('div', { class: 'kv' },
              h('span', { class: 'muted' }, field.label),
              h('span', { class: 'ellipsis', title: field.value }, field.value)));
          });
          if (!(data.fields || []).length) {
            grid.appendChild(h('div', { class: 'muted small' },
              '导出 JSON 里没有可识别的字段。'));
          }
          var pre = h('pre', {
            class: 'job-log',
            style: 'max-height:300px;overflow:auto;white-space:pre-wrap;'
              + 'word-break:break-all;margin-top:8px'
          });
          pre.textContent = data.text || '';
          var actions = h('div', { class: 'toolbar', style: 'margin-top:8px' });
          if (item.url) {
            actions.appendChild(h('a', {
              class: 'btn', href: item.url, target: '_blank',
              rel: 'noopener noreferrer'
            }, '打开原链接'));
          }
          actions.appendChild(h('span', { class: 'muted small' },
            data.file + ' · ' + fmtBytes(data.size) + ' · ' + data.mtime));
          body.replaceChildren(
            grid, actions,
            h('div', { class: 'muted small', style: 'margin-top:8px' },
              '导出 JSON 原文' + (data.truncated ? '（已截断，最多 200KB）' : '')),
            pre);
        }).catch(function (error) {
          body.replaceChildren(h('div', { class: 'muted' },
            '详情读取失败：' + error.message));
        });
    }

  function renderAssets(root) {
    setLoading(root, '正在读取资产概览…');
    api('/api/assets/summary').then(function (summary) {
      var tabs = h('div', { class: 'tabs' });
      var host = h('div');
      [['entries', '资源归档'], ['db', '采集记录'], ['local', '本地文件'], ['offline', '活动视频']].forEach(function (pair) {
        tabs.appendChild(h('button', {
          class: 'tab' + (state.assets.tab === pair[0] ? ' active' : ''),
          type: 'button', dataset: { tab: pair[0] },
          onclick: function () {
            state.assets.tab = pair[0];
            tabs.querySelectorAll('.tab').forEach(function (button) {
              button.classList.toggle('active', button.dataset.tab === pair[0]);
            });
            renderTab();
          }
        }, pair[1]));
      });

      function renderTab() {
        if (state.assets.tab === 'entries') renderEntries(host);
        else if (state.assets.tab === 'db') renderDb(host);
        else if (state.assets.tab === 'offline') renderOffline(host);
        else renderLocal(host, summary);
      }

      root.replaceChildren(
        h('div', { class: 'grid cols-4' },
          statCard('导出 JSON 缓存', fmtNumber(summary.index.json_rows), '索引库记录'),
          statCard('媒体目录缓存', fmtNumber(summary.index.media_rows), '索引库记录'),
          statCard('本地分类', fmtNumber(summary.categories.length), '可浏览的导出目录'),
          statCard('导出根目录', summary.export_root_name || '-', '仅显示目录名')),
        h('div', { class: 'card', style: 'margin-top:12px' }, tabs, host));
      renderTab();
    }).catch(function (error) {
      setError(root, error, function () { renderAssets(root); });
    });
  }

  function renderEntries(host) {
    host.replaceChildren();
    var tableHost = h('div');
    var jobHost = h('div');
    var resultHost = h('div');
    var pagerHost = h('div', { class: 'pager' });
    var search = h('input', { class: 'input grow', placeholder: '搜索标题或作者', value: state.assets.q });
    var platform = h('select', { class: 'select' },
      h('option', { value: '' }, '全部平台'),
      h('option', { value: 'douyin' }, '抖音'),
      h('option', { value: 'bilibili' }, 'B站'),
      h('option', { value: 'weibo' }, '微博'),
      h('option', { value: 'kuaishou' }, '快手'),
      h('option', { value: 'xiaohongshu' }, '小红书'));
    platform.value = state.assets.platform;
    var quality = h('select', { class: 'select', title: 'B站视频画质' },
      h('option', { value: '最高画质' }, '最高画质'),
      h('option', { value: '4K' }, '4K'),
      h('option', { value: '1080P60' }, '1080P60'),
      h('option', { value: '1080P' }, '1080P'),
      h('option', { value: '720P' }, '720P'));
    var statusSel = h('select', { class: 'select', title: '媒体完整度筛选' },
      h('option', { value: '' }, '全部状态'),
      h('option', { value: 'missing' }, '该下未下'),
      h('option', { value: 'partial' }, '部分下载'),
      h('option', { value: 'ok' }, '已完整'),
      h('option', { value: 'text' }, '纯文本'),
      h('option', { value: 'nodl' }, '不可下载'));
    statusSel.value = state.assets.status || '';
    var dlBtn = h('button', { class: 'btn primary', type: 'button' }, '下载选中');
    var selectAll = h('input', { type: 'checkbox', title: '全选本页' });
    var selectedLabel = h('span', { class: 'muted small' });
    var countsLabel = h('span', { class: 'muted small' });
    var selected = state.assets.dlSelected || (state.assets.dlSelected = new Set());
    var running = false;
    var pageItems = [];
    var pageMeta = null;
    var rowNodes = new Map();
    var knownItems = state.assets.entryKnown || (state.assets.entryKnown = new Map());
    var tableBody = null;
    var requestSeq = 0;
    var loading = false;
    var pendingRequest = null;
    var STATUS_BADGE = {
      ok: ['已完整', 'ok'], partial: ['部分下载', 'warn'],
      missing: ['该下未下', 'danger'], text: ['纯文本', ''],
      nodl: ['不可下载', 'warn']
    };

    function updateButtons() {
      dlBtn.disabled = running || selected.size === 0;
      dlBtn.textContent = running ? '下载中…' : '下载选中';
      selectedLabel.textContent = selected.size ? '已选 ' + selected.size + ' 条' : '';
      var checked = 0;
      pageItems.forEach(function (item) {
        var node = rowNodes.get(item.path);
        var isChecked = selected.has(item.path);
        if (node) node.element.querySelector('input[type="checkbox"]').checked = isChecked;
        if (isChecked) checked += 1;
      });
      selectAll.disabled = loading || !pageItems.length;
      selectAll.checked = !!pageItems.length && checked === pageItems.length;
      selectAll.indeterminate = checked > 0 && checked < pageItems.length;
    }

    function scopeKey() {
      return JSON.stringify([state.assets.page, state.assets.q,
        state.assets.platform, state.assets.status || '']);
    }

    function updateCounts() {
      var parts = [];
      if (pageMeta && pageMeta.counts) {
        ['ok', 'partial', 'missing', 'text', 'nodl'].forEach(function (key) {
          if (pageMeta.counts[key]) {
            parts.push(((pageMeta.labels || {})[key] || key) + ' ' + pageMeta.counts[key]);
          }
        });
      }
      countsLabel.textContent = parts.join(' · ');
    }

    function matchesView(item) {
      if (!item) return false;
      var keyword = (state.assets.q || '').toLowerCase();
      return (!state.assets.platform || item.platform === state.assets.platform)
        && (!keyword || ((item.title || '') + ' ' + (item.author || '')).toLowerCase().indexOf(keyword) >= 0)
        && (!state.assets.status || item.status === state.assets.status);
    }

    function refreshRows(paths) {
      var scope = scopeKey();
      var seq = requestSeq;
      return post('/api/assets/entries/refresh', { paths: paths }).then(function (data) {
        if (!host.isConnected || seq !== requestSeq || scope !== scopeKey()) return;
        var updates = new Map((data.items || []).map(function (item) { return [item.path, item]; }));
        var removed = new Set(data.removed || []);
        var membershipChanged = false;
        paths.forEach(function (path) {
          var previous = knownItems.get(path);
          var next = updates.get(path);
          if (removed.has(path)) {
            selected.delete(path);
            knownItems.delete(path);
          } else if (next) {
            knownItems.set(path, next);
          } else {
            return;
          }
          var wasVisible = matchesView(previous);
          var isVisible = matchesView(next);
          if (wasVisible !== isVisible || removed.has(path)) membershipChanged = true;
          if (pageMeta && pageMeta.counts && previous && next && wasVisible && isVisible
              && previous.status !== next.status) {
            pageMeta.counts[previous.status] = Math.max(0, (pageMeta.counts[previous.status] || 0) - 1);
            pageMeta.counts[next.status] = (pageMeta.counts[next.status] || 0) + 1;
          }
        });
        if (membershipChanged) return load();
        if (!pageMeta) return;
        pageMeta.items = pageItems.map(function (item) { return updates.get(item.path) || item; });
        renderPage(pageMeta);
      }).catch(function (error) {
        if (host.isConnected && scope === scopeKey()) {
          toast('资源状态刷新失败：' + error.message, 'error');
        }
      });
    }

    function load() {
      var seq = ++requestSeq;
      var scope = scopeKey();
      if (pendingRequest) pendingRequest.abort();
      var controller = new AbortController();
      pendingRequest = controller;
      var timedOut = false;
      var timeout = setTimeout(function () {
        timedOut = true;
        controller.abort();
      }, 30000);
      loading = true;
      updateButtons();
      tableHost.setAttribute('aria-busy', 'true');
      if (!tableBody) setLoading(tableHost, '正在读取资源归档…');
      var url = '/api/assets/entries-status?page=' + state.assets.page
        + '&page_size=20&q=' + encodeURIComponent(state.assets.q)
        + '&platform=' + encodeURIComponent(state.assets.platform)
        + '&status=' + encodeURIComponent(state.assets.status || '');
      return api(url, { signal: controller.signal })
        .then(function (data) {
          if (!tableHost.isConnected || seq !== requestSeq || scope !== scopeKey()) return;
          renderPage(data);
        }).catch(function (error) {
          if (!tableHost.isConnected || seq !== requestSeq || scope !== scopeKey()) return;
          if (timedOut) error = new Error('读取资源归档超时，请重试。');
          if (tableBody) toast('资源清单刷新失败：' + error.message, 'error');
          else setError(tableHost, error, load);
        }).finally(function () {
          clearTimeout(timeout);
          if (seq !== requestSeq) return;
          pendingRequest = null;
          loading = false;
          tableHost.removeAttribute('aria-busy');
          updateButtons();
        });
    }

    function makeRow(item) {
            var check = h('input', {
              type: 'checkbox', checked: selected.has(item.path)
            });
            check.addEventListener('change', function () {
              if (check.checked) selected.add(item.path);
              else selected.delete(item.path);
              updateButtons();
            });
            var title = item.url
              ? h('a', { href: item.url, target: '_blank', rel: 'noopener noreferrer' }, item.title)
              : item.title;
            var badge = STATUS_BADGE[item.status];
            var statusCell = badge
              ? h('span', { class: badge[1] ? ('badge ' + badge[1]) : 'muted small' }, badge[0])
              : '-';
            var mediaInfo = item.n_img || item.n_vid
              ? (item.n_img ? '图 ' + item.n_img : '') +
                (item.n_img && item.n_vid ? ' / ' : '') +
                (item.n_vid ? '视 ' + item.n_vid : '')
              : '';
            var detailBtn = h('button', {
              class: 'btn', type: 'button', title: '查看导出 JSON 字段与原文'
            }, '详情');
            detailBtn.addEventListener('click', function () {
              openEntryDetail(item);
            });
            var noDlBtn = h('button', {
              class: 'btn', type: 'button', title: item.no_dl
                ? '解除后重新计入媒体完整度并可下载'
                : '标记后不计入「该下未下」，下载时跳过'
            }, item.no_dl ? '解除' : '标记');
            noDlBtn.addEventListener('click', function () {
              if (!window.confirm(item.no_dl
                ? '解除「' + (item.title || '该条目') + '」的不可下载标记？'
                : '将「' + (item.title || '该条目') + '」标记为不可下载？\n'
                  + '标记后不计入「该下未下」，下载时会被跳过。')) {
                return;
              }
              noDlBtn.disabled = true;
              post('/api/assets/no-dl', {
                path: item.path, marked: !item.no_dl
              }).then(function (result) {
                toast((result && result.message) || '已保存', 'success');
                return refreshRows([item.path]);
              }).catch(function (error) {
                toast('操作失败：' + error.message, 'error');
              }).finally(function () {
                noDlBtn.disabled = false;
              });
            });
            return h('tr', { dataset: { entryPath: item.path } },
              h('td', null, check),
              h('td', { class: 'ellipsis' }, title),
              h('td', null, item.author || '-'),
              h('td', null, platformLabel(item.platform)),
              h('td', null, statusCell),
              h('td', { class: 'muted small' }, mediaInfo || '-'),
              h('td', null, fmtTime(item.publish_time)),
              h('td', { class: 'num' }, fmtNumber(item.play)),
              h('td', { class: 'num' }, fmtNumber(item.like)),
              h('td', { class: 'ellipsis' },
                h('a', {
                  href: '#', title: '查看详情', onclick: function (event) {
                    event.preventDefault();
                    openEntryDetail(item);
                  }
                }, item.file || '-')),
              h('td', null, h('div', { class: 'toolbar' }, detailBtn, noDlBtn)));
    }

    function renderPage(data) {
      var scrollX = window.scrollX, scrollY = window.scrollY;
      pageMeta = data;
      pageItems = data.items || [];
      state.assets.page = data.page;
      updateCounts();
      if (!pageItems.length) {
        tableHost.replaceChildren(empty('没有匹配的导出 JSON。可清空搜索词或切换平台。'));
        tableBody = null;
        rowNodes.clear();
        pagerHost.replaceChildren();
        updateButtons();
        return;
      }
      if (!tableBody) {
        tableBody = h('tbody');
        tableHost.replaceChildren();
        if (data.truncated) {
          tableHost.appendChild(h('div', { class: 'muted small', style: 'margin:6px 2px' },
            '资源归档仅展示前 2000 条 JSON 概览。'));
        }
        tableHost.appendChild(h('div', { class: 'table-wrap' },
            h('table', null,
              h('thead', null, h('tr', null,
                h('th', { style: 'width:36px' }, ''),
                h('th', null, '标题'), h('th', null, '作者'), h('th', null, '平台'),
                h('th', null, '状态'), h('th', null, '本地媒体'),
                h('th', null, '发布时间'), h('th', { class: 'num' }, '播放'),
                h('th', { class: 'num' }, '点赞'), h('th', null, '导出文件'),
                h('th', null, '操作'))),
              tableBody)));
      }
      var desired = new Set(pageItems.map(function (item) { return item.path; }));
      rowNodes.forEach(function (entry, path) {
        if (!desired.has(path)) {
          entry.element.remove();
          rowNodes.delete(path);
        }
      });
      var cursor = tableBody.firstChild;
      pageItems.forEach(function (item) {
        knownItems.set(item.path, item);
        var fingerprint = JSON.stringify(item);
        var entry = rowNodes.get(item.path);
        if (!entry || entry.fingerprint !== fingerprint) {
          var node = makeRow(item);
          if (entry) {
            if (cursor === entry.element) cursor = node;
            entry.element.replaceWith(node);
          }
          entry = { element: node, fingerprint: fingerprint };
          rowNodes.set(item.path, entry);
        }
        if (entry.element === cursor) cursor = cursor.nextSibling;
        else tableBody.insertBefore(entry.element, cursor);
      });
      updateButtons();
      pager(pagerHost, data.page, data.pages, data.total, function (page) {
        state.assets.page = page;
        load();
      });
      window.scrollTo(scrollX, scrollY);
    }

    selectAll.addEventListener('change', function () {
      pageItems.forEach(function (item) {
        if (selectAll.checked) selected.add(item.path);
        else selected.delete(item.path);
      });
      updateButtons();
    });

    statusSel.addEventListener('change', function () {
      state.assets.status = statusSel.value;
      state.assets.page = 1;
      load();
    });

    dlBtn.addEventListener('click', function () {
      if (!selected.size || running) return;
      var paths = Array.from(selected).slice(0, 50);
      running = true;
      updateButtons();
      post('/api/assets/download', {
        paths: paths, quality: quality.value
      }).then(function (data) {
        watchJob(jobHost, data.job, function (job) {
          running = false;
          updateButtons();
          var summary = job.result && job.result.summary
            ? job.result.summary : '下载完成';
          toast(summary, 'success');
          showResult(job);
        }, {
          cancelable: true,
          onSettled: function (job) {
            running = false;
            ((job.result || {}).results || []).forEach(function (result) {
              if (result.ok) selected.delete(result.file);
            });
            updateButtons();
            if (job.status !== 'done') showResult(job);
            refreshRows(paths);
            if (job.status === 'cancelled') {
              toast('下载已取消', 'info');
            }
          }
        });
      }).catch(function (error) {
        running = false;
        updateButtons();
        toast('下载失败：' + error.message, 'error');
      });
    });

    function showResult(job) {
      var result = job.result || {};
      var rows = result.results || [];
      if (!rows.length) return;
      var head = h('tr', null,
        h('th', null, '条目'), h('th', null, '结果'), h('th', null, '产出'));
      var body = h('tbody');
      rows.forEach(function (row) {
        var parts = [];
        if (row.kind === 'video') {
          parts.push(row.path ? '视频 ' + row.path : '视频 ×' + (row.videos || 1));
          if (row.skipped) parts.push('跳过已有 ' + row.skipped);
          if (row.covers) parts.push('封面 ' + row.covers);
        } else if (row.kind === 'images') {
          var segs = [];
          if (row.images) segs.push('图片 ' + row.images);
          if (row.live) segs.push('Live图 ' + row.live);
          if (row.covers) segs.push('封面 ' + row.covers);
          if (row.skipped) segs.push('跳过已有 ' + row.skipped);
          parts.push(segs.join(' / ') || '无新文件');
        }
        body.appendChild(h('tr', null,
          h('td', { class: 'ellipsis' }, row.title || row.file),
          h('td', null, row.ok ? '成功' : '失败'),
          h('td', { class: 'muted small' }, row.ok ? (parts.join('；') || '-') : (row.error || '-'))));
      });
      resultHost.replaceChildren(h('div', { class: 'card', style: 'margin:12px 0' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          result.summary || '下载结果'),
        h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, head), body))));
    }

    search.addEventListener('input', function () {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(function () {
        state.assets.q = search.value.trim();
        state.assets.page = 1;
        load();
      }, 320);
    });
    platform.addEventListener('change', function () {
      state.assets.platform = platform.value;
      state.assets.page = 1;
      load();
    });
    host.appendChild(h('div', { class: 'toolbar' },
      search, platform, statusSel, h('span', { style: 'flex:1' }),
      h('label', { class: 'muted small' }, selectAll, ' 本页'),
      selectedLabel, countsLabel, quality, dlBtn));
    host.appendChild(jobHost);
    host.appendChild(tableHost);
    host.appendChild(resultHost);
    host.appendChild(pagerHost);
    load();
  }

  function renderDb(host) {
    host.replaceChildren();
    var controls = h('div', { class: 'toolbar' });
    var actions = h('div', { class: 'toolbar' });
    var tableHost = h('div');
    var pagerHost = h('div', { class: 'pager' });
    var platform = h('select', { class: 'select' });
    var search = h('input', { class: 'input grow', placeholder: '搜索标题、作者、正文或作品 ID', value: state.assets.dbQ });
    var columns = null;
    var selected = new Set();
    var rows = [];
    var busy = false;
    var loading = false;
    var queryPending = false;
    var requestSeq = 0;
    var selectAll = h('button', { class: 'btn', type: 'button', onclick: function () {
      rows.forEach(function (row) { selected.add(row.dedup_key); });
      syncChecks();
    } }, '全选');
    var clear = h('button', { class: 'btn', type: 'button', onclick: function () {
      selected.clear();
      syncChecks();
    } }, '清除');
    var remove = h('button', { class: 'btn danger', type: 'button', onclick: function () {
      deleteRows(Array.from(selected));
    } }, '删除所选');
    var count = h('span', { class: 'muted small' }, '已勾选 0 条');
    var refresh = h('button', { class: 'btn', type: 'button', onclick: function () {
      api('/api/assets/db/tables').then(function (data) {
        updateTables(data.tables);
        return load(true);
      }).catch(function (error) { toast(error.message, 'error'); });
    } }, '刷新');
    actions.append(selectAll, clear, remove, count);
    controls.append(platform, search, refresh);
    host.append(controls, actions, tableHost, pagerHost);

    function syncChecks() {
      tableHost.querySelectorAll('input[data-db-key]').forEach(function (box) {
        box.checked = selected.has(box.dataset.dbKey);
      });
      syncControls();
    }

    function syncControls() {
      var disabled = busy || loading;
      platform.disabled = search.disabled = refresh.disabled = disabled;
      selectAll.disabled = disabled || queryPending || !rows.length;
      clear.disabled = remove.disabled = disabled || queryPending || !selected.size;
      count.textContent = '已勾选 ' + selected.size + ' 条';
      tableHost.querySelectorAll('input, button').forEach(function (control) {
        control.disabled = disabled || queryPending;
      });
      pagerHost.querySelectorAll('button').forEach(function (button) {
        button.disabled = disabled || queryPending || button.dataset.boundaryDisabled === '1';
      });
    }

    function updateTables(tables) {
      platform.replaceChildren();
      tables.forEach(function (table) {
        platform.appendChild(h('option', { value: table.name }, table.name + '（' + fmtNumber(table.rows) + ' 行）'));
      });
      var names = tables.map(function (table) { return table.name; });
      if (names.indexOf(state.assets.dbPlatform) < 0) {
        state.assets.dbPlatform = names.indexOf('douyin') >= 0 ? 'douyin' : (names[0] || '');
        state.assets.dbPage = 1;
      }
      platform.value = state.assets.dbPlatform;
    }

    function deleteRows(keys) {
      if (busy || loading || queryPending || !keys.length) return;
      if (!window.confirm('删除「' + state.assets.dbPlatform + '」中的 ' + keys.length
        + ' 条记录？\n\n仅删除数据库记录，不删除已导出的文件。此操作不可恢复。')) return;
      busy = true;
      syncControls();
      post('/api/assets/db/delete', {
        platform: state.assets.dbPlatform, keys: keys, confirmed: true
      }).then(function (data) {
        keys.forEach(function (key) { selected.delete(key); });
        updateTables(data.tables);
        toast('已删除 ' + data.deleted + ' 条', 'success');
        return load(true);
      }).catch(function (error) {
        toast('删除失败：' + error.message, 'error');
      }).finally(function () {
        busy = false;
        syncControls();
      });
    }

    setLoading(tableHost, '正在读取数据库表…');
    api('/api/assets/db/tables').then(function (data) {
      updateTables(data.tables);
      if (!data.tables.length) {
        tableHost.replaceChildren(empty('暂无增量采集数据库。先在桌面端完成一次账号增量采集。'));
        syncControls();
        return;
      }
      platform.addEventListener('change', function () {
        state.assets.dbPlatform = platform.value;
        state.assets.dbPage = 1;
        selected.clear();
        load();
      });
      search.addEventListener('input', function () {
        clearTimeout(searchTimer);
        queryPending = true;
        syncControls();
        searchTimer = setTimeout(function () {
          queryPending = false;
          state.assets.dbQ = search.value.trim();
          state.assets.dbPage = 1;
          selected.clear();
          load();
        }, 320);
      });
      load();
    }).catch(function (error) { setError(tableHost, error); });

    function load(preserveScroll) {
      var seq = ++requestSeq;
      var scrollX = window.scrollX, scrollY = window.scrollY;
      loading = true;
      syncControls();
      if (!preserveScroll) setLoading(tableHost, '正在查询…');
      return api('/api/assets/db/rows?platform=' + encodeURIComponent(state.assets.dbPlatform) +
        '&page=' + state.assets.dbPage + '&page_size=50&q=' + encodeURIComponent(state.assets.dbQ) +
        '&order_by=' + encodeURIComponent(state.assets.dbOrder) + '&ascending=' + (state.assets.dbAsc ? '1' : '0'))
        .then(function (data) {
          if (seq !== requestSeq || !host.isConnected) return;
          state.assets.dbPage = data.page;
          columns = data.columns;
          rows = data.rows;
          var visible = new Set(rows.map(function (row) { return row.dedup_key; }));
          selected.forEach(function (key) { if (!visible.has(key)) selected.delete(key); });
          if (!data.rows.length) {
            tableHost.replaceChildren(empty('没有匹配的数据。可清空搜索词或切换平台。'));
            pagerHost.replaceChildren();
            return;
          }
          var head = h('tr', null, h('th', null, ''));
          columns.forEach(function (column) {
            head.appendChild(h('th', {
              class: 'sortable', dataset: { order: column },
              onclick: function () {
                if (busy || loading) return;
                if (state.assets.dbOrder === column) state.assets.dbAsc = !state.assets.dbAsc;
                else { state.assets.dbOrder = column; state.assets.dbAsc = false; }
                state.assets.dbPage = 1;
                selected.clear();
                load();
              }
            }, dbColumnLabel(column), state.assets.dbOrder === column ? (state.assets.dbAsc ? ' ↑' : ' ↓') : ''));
          });
          head.appendChild(h('th', null, '操作'));
          var body = h('tbody');
          data.rows.forEach(function (row) {
            var box = h('input', { type: 'checkbox', checked: selected.has(row.dedup_key),
              dataset: { dbKey: row.dedup_key }, 'aria-label': '勾选记录',
              onchange: function () {
                if (box.checked) selected.add(row.dedup_key);
                else selected.delete(row.dedup_key);
                syncControls();
              } });
            var tr = h('tr', null, h('td', null, box));
            columns.forEach(function (column) {
              var value = row[column];
              if (value === null || value === undefined) value = '';
              var text = String(value);
              if (text.length > 300) text = text.slice(0, 300) + '…';
              tr.appendChild(h('td', { class: column === 'description' ? 'ellipsis' : '' }, text));
            });
            tr.appendChild(h('td', null, h('button', {
              class: 'btn danger', type: 'button',
              onclick: function () { deleteRows([row.dedup_key]); }
            }, '删除')));
            body.appendChild(tr);
          });
          tableHost.replaceChildren(h('div', { class: 'table-wrap' },
            h('table', { class: 'db-table' }, h('thead', null, head), body)));
          pager(pagerHost, data.page, data.pages, data.total, function (page) {
            if (busy || loading) return;
            state.assets.dbPage = page;
            selected.clear();
            load();
          });
          pagerHost.querySelectorAll('button').forEach(function (button) {
            button.dataset.boundaryDisabled = button.disabled ? '1' : '0';
          });
          if (preserveScroll) window.scrollTo(scrollX, scrollY);
        }).catch(function (error) {
          if (seq === requestSeq) setError(tableHost, error, function () { load(); });
        }).finally(function () {
          if (seq === requestSeq) {
            loading = false;
            syncControls();
          }
        });
    }
  }

  var audioRenderGeneration = 0;
  function renderAudio(host) {
    var generation = ++audioRenderGeneration;
    function currentAudio() {
      return host.isConnected && state.route === 'audio' && generation === audioRenderGeneration;
    }
    host.replaceChildren();
    setLoading(host, '正在读取音频设置与来源…');
    Promise.all([api('/api/tools/audio/settings'), api('/api/tools/audio/sources?limit=200')]).then(function (data) {
      if (!currentAudio()) return;
      var settings = data[0], sourceData = data[1], items = sourceData.files || [];
      var busy = false, readers = {}, cleanupData = null, cleanSelected = new Set();
      var selected = state.audio.selected;
      var known = new Set(items.map(function (item) { return item.path; }));
      Array.from(selected).forEach(function (path) { if (!known.has(path)) selected.delete(path); });
      host.replaceChildren();
      host.appendChild(h('div', { class: 'grid cols-3', style: 'margin-bottom:12px' },
        statCard('视频', items.filter(function (item) { return item.kind === 'video'; }).length, '已读取来源'),
        statCard('音频', items.filter(function (item) { return item.kind === 'audio'; }).length, '可直接转字幕'),
        statCard('输出', '同目录', '原始音频保留')));
      if (sourceData.truncated || sourceData.excluded) host.appendChild(h('div', { class: 'card muted small', style: 'margin-bottom:12px' },
        '扫描有未列出或被拒绝的项目；当前仅显示已核验部分。请缩小工作目录后刷新。'));
      var configPanel = h('div', { class: 'card', style: 'margin-bottom:12px' });
      var configForm = h('div', { class: 'grid cols-2' });
      var configStatus = h('span', { class: 'muted small', 'aria-live': 'polite' });
      var save = h('button', { class: 'btn primary', type: 'button' }, '保存音频设置');
      configPanel.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '音频与语音设置'));
      configPanel.appendChild(configForm);
      configPanel.appendChild(h('div', { class: 'toolbar', style: 'margin-top:8px' }, configStatus, h('span', { style: 'flex:1' }), save));
      host.appendChild(configPanel);
      Object.keys(settings.fields || {}).forEach(function (key) {
        var spec = settings.fields[key], value = settings.values[key], control;
        if (spec.type === 'bool') {
          control = h('input', { type: 'checkbox', checked: value === true });
          configForm.appendChild(h('label', { class: 'check small', style: 'align-self:center' }, control, ' ' + spec.label));
          readers[key] = function () { return control.checked; };
          return;
        }
        if (spec.type === 'select') {
          control = h('select', { class: 'select', 'aria-label': spec.label, style: 'width:100%' });
          (spec.choices || []).forEach(function (choice) { control.appendChild(h('option', { value: choice[0] }, choice[1])); });
          control.value = String(value);
        } else {
          control = h('input', { class: 'input', style: 'width:100%;min-width:0', 'aria-label': spec.label,
            type: spec.type === 'float' || spec.type === 'int' ? 'number' : 'text', value: String(value),
            min: spec.min, max: spec.max, step: spec.step || (spec.type === 'int' ? 1 : undefined), maxlength: spec.max_length });
        }
        configForm.appendChild(h('label', { class: 'small' }, h('div', { style: 'margin-bottom:4px' }, spec.label), control));
        readers[key] = spec.type === 'float' || spec.type === 'int'
          ? function () { return control.value === '' ? null : Number(control.value); } : function () { return control.value; };
      });
      var all = h('input', { type: 'checkbox' });
      var countLabel = h('span', { class: 'muted small' });
      var refresh = h('button', { class: 'btn', type: 'button' }, '刷新音频来源');
      var extract = h('button', { class: 'btn primary', type: 'button' }, '提取并按设置转录');
      var onlySubtitle = h('button', { class: 'btn', type: 'button' }, '仅转字幕');
      var summarize = h('button', { class: 'btn', type: 'button' }, '转录并总结');
      host.appendChild(h('div', { class: 'toolbar', style: 'flex-wrap:wrap' }, h('label', { class: 'check small' }, all, ' 全选来源'),
        countLabel, h('span', { style: 'flex:1' }), refresh, onlySubtitle, summarize, extract));
      var list = h('div'), jobHost = h('div'), receipt = h('div');
      host.appendChild(list); host.appendChild(jobHost); host.appendChild(receipt);
      function lock() {
        host.querySelectorAll('input,select,button').forEach(function (control) { control.disabled = busy; });
        extract.disabled = busy || !selected.size;
        onlySubtitle.disabled = summarize.disabled = busy || !selected.size || settings.capabilities.transcribe !== true;
        cleanPreview.disabled = busy || !cleanSelected.size;
        all.checked = items.length > 0 && selected.size === items.length;
        all.indeterminate = selected.size > 0 && selected.size < items.length;
        countLabel.textContent = '已选 ' + selected.size + ' 个';
      }
      function drawSources() {
        list.replaceChildren();
        if (!items.length) { list.appendChild(empty('当前没有可处理的视频或音频。')); return; }
        var body = h('tbody');
        var columns = [{key:'name',label:'文件名'},{key:'kind',label:'类型'},{key:'dir',label:'目录'}, {key:'size',label:'大小'}];
        var head = h('tr', null, h('th', {style:'width:36px'}, ''));
        columns.forEach(function (column) {
          head.appendChild(h('th', {class:'sortable', onclick:function () { if (!busy) { cycleSort(state.audio,column.key); drawSources(); lock(); } }},
            column.label + (state.audio.order === column.key ? state.audio.asc ? ' ↑' : ' ↓' : '')));
        });
        sortRows(items,columns,state.audio).forEach(function (item) {
          var check = h('input',{type:'checkbox',checked:selected.has(item.path),'aria-label':'选择音频来源 '+item.name});
          check.addEventListener('change',function () { if(check.checked)selected.add(item.path);else selected.delete(item.path);lock(); });
          body.appendChild(h('tr',null,h('td',null,check),h('td',{style:'overflow-wrap:anywhere'},item.name),h('td',null,item.kind==='video'?'视频':'音频'),
            h('td',{class:'muted small'},item.dir||'根目录'),h('td',{class:'num'},fmtBytes(item.size))));
        });
        list.appendChild(h('div',{class:'table-wrap'},h('table',{class:'db-table',style:'table-layout:fixed;width:100%'},h('thead',null,head),body)));
      }
      function showReceipt(job) {
        var result = job.result || {};
        receipt.replaceChildren(h('div',{class:'row-title',style:'margin:12px 0 8px'},result.summary || job.error || '任务未完成'));
        if(result.error)receipt.appendChild(h('div',{class:'muted small'},result.error));
        (result.results||[]).forEach(function(row){
          var box=h('div',{class:'card small',style:'margin:6px 0;overflow-wrap:anywhere'},row.file||row.path||'');
          (row.outputs||[]).forEach(function(output){box.appendChild(h('div',null,'音频：'+output.path+(output.reused?'（复用）':'')));});
          if(row.error)box.appendChild(h('div',null,row.error));
          if(row.backup)box.appendChild(h('div',null,'恢复路径：'+row.backup));
          receipt.appendChild(box);
        });
        (result.receipts||[]).forEach(function(row){
          receipt.appendChild(h('div',{class:'small',style:'overflow-wrap:anywhere'},'文件：'+(row.path||row.name||'')
            +(row.backup?'；恢复路径：'+row.backup:'')+'；写后核验：'+(row.verified===true?'已通过':'待核对')));
        });
        if(job.status==='done' && !result.error && !result.failed && (result.transcripts||[]).length){
          var handoff=h('button',{class:'btn',type:'button'},'带入直播总结');
          handoff.addEventListener('click',function(){state.summaryHandoff={rels:result.transcripts.map(function(item){return item.rel;}),autoStart:false};navigate('livestream_summary');});
          receipt.appendChild(handoff);
        }
      }
      function run(cleanup, options) {
        if(busy || (cleanup ? !cleanSelected.size : !selected.size))return;
        busy=true;lock();
        var payload=cleanup?{paths:Array.from(cleanSelected)}:Object.assign({paths:Array.from(selected)},options);
        post('/api/tools/audio/'+(cleanup?'cleanup/preview':'preview'),payload).then(function(plan){
          if(!currentAudio())return null;
          var lines=(plan.items||[]).map(function(item){return item.path+(item.outputs&&item.outputs.length?' → '+item.outputs.map(function(output){return output.path+(output.reuse?'（复用）':'');}).join('、'):'');});
          if(!window.confirm((cleanup?'确认移入音频恢复备份？':'确认按服务器预览处理音频？')+'\n\n'+lines.join('\n')+'\n\n'+plan.note))return null;
          return post('/api/tools/audio/'+(cleanup?'cleanup':'extract'),{plan_id:plan.plan_id,confirmed:true});
        }).then(function(data){
          if(!currentAudio())return;
          if(!data){busy=false;lock();return;}
          watchJob(jobHost,data.job,function(){},{cancelable:true,onSettled:function(job){
            if(!currentAudio())return;
            busy=false;showReceipt(job);lock();
            if(cleanup){cleanSelected.clear();cleanupData=null;cleanAll.checked=false;cleanAll.indeterminate=false;cleanNote.textContent='已选 0 项；清理完成或已停止，请重新读取候选后继续。';cleanupList.replaceChildren();lock();}
          }});
        }).catch(function(error){if(currentAudio()){busy=false;lock();toast('音频任务未能开始：'+error.message,'error');}});
      }
      extract.addEventListener('click',function(){run(false,{summarize:false});});
      onlySubtitle.addEventListener('click',function(){run(false,{transcribe:true,summarize:false});});
      summarize.addEventListener('click',function(){run(false,{transcribe:true,summarize:true});});
      all.addEventListener('change',function(){selected.clear();if(all.checked)items.forEach(function(item){selected.add(item.path);});drawSources();lock();});
      refresh.addEventListener('click',function(){if(!busy)renderAudio(host);});
      save.addEventListener('click',function(){
        if(busy)return;var payload={};Object.keys(readers).forEach(function(key){payload[key]=readers[key]();});busy=true;lock();configStatus.textContent='正在保存…';
        post('/api/tools/audio/settings',payload).then(function(saved){if(currentAudio()){settings=saved;configStatus.textContent='已保存，后续任务使用新设置。';}})
          .catch(function(error){if(currentAudio())configStatus.textContent='保存失败，当前输入保留：'+error.message;})
          .finally(function(){if(currentAudio()){busy=false;lock();}});
      });
      var cleanupPanel=h('div',{class:'card',style:'margin-top:12px'});
      var cleanLoad=h('button',{class:'btn',type:'button'},'读取清理候选');
      var cleanGroup=h('select',{class:'select','aria-label':'音频清理日期目录'},h('option',{value:''},'全部日期目录'));
      var onlyToday=h('input',{type:'checkbox'});
      var cleanAll=h('input',{type:'checkbox'});
      var cleanPreview=h('button',{class:'btn',type:'button'},'预览音频清理');
      var cleanupList=h('div'), cleanNote=h('div',{class:'muted small',style:'margin:8px 0'},'仅扫描根目录和日期目录的音频；先读取候选，再选择移入恢复备份。');
      cleanupPanel.appendChild(h('div',{class:'row-title',style:'margin-bottom:8px'},'按日期清理音频'));
      cleanupPanel.appendChild(h('div',{class:'toolbar',style:'flex-wrap:wrap'},cleanLoad,cleanGroup,h('label',{class:'check small'},onlyToday,' 仅今天修改'),
        h('label',{class:'check small'},cleanAll,' 全选当前列表'),h('span',{style:'flex:1'}),cleanPreview));
      cleanupPanel.appendChild(cleanNote);cleanupPanel.appendChild(cleanupList);host.appendChild(cleanupPanel);
      function cleanVisible(){return !cleanupData?[]:(cleanupData.files||[]).filter(function(item){return(!cleanGroup.value||item.group===cleanGroup.value)&&(!onlyToday.checked||item.today);}).slice(0,200);}
      function drawCleanup(){
        cleanupList.replaceChildren();var visible=cleanVisible();
        visible.forEach(function(item){var check=h('input',{type:'checkbox',checked:cleanSelected.has(item.path)});
          check.addEventListener('change',function(){if(check.checked)cleanSelected.add(item.path);else cleanSelected.delete(item.path);drawCleanup();});
          cleanupList.appendChild(h('label',{class:'check small',style:'display:flex;margin:6px 0;overflow-wrap:anywhere'},check,' '+item.path+' · '+fmtBytes(item.size)));
        });
        cleanAll.checked=visible.length>0&&visible.every(function(item){return cleanSelected.has(item.path);});
        cleanAll.indeterminate=visible.some(function(item){return cleanSelected.has(item.path);})&&!cleanAll.checked;
        if(cleanupData)cleanNote.textContent=(cleanupData.truncated?'候选扫描不完整。':'')+'当前列出 '+visible.length+' 项（最多200项），已选 '+cleanSelected.size+' 项。'+(cleanupData.note||'');
        lock();
      }
      cleanLoad.addEventListener('click',function(){if(busy)return;busy=true;lock();
        api('/api/tools/audio/cleanup').then(function(data){if(!currentAudio())return;cleanupData=data;cleanSelected.clear();
          cleanGroup.replaceChildren(h('option',{value:''},'全部日期目录'));(data.groups||[]).forEach(function(group){cleanGroup.appendChild(h('option',{value:group.name},group.name));});
        }).catch(function(error){if(currentAudio())cleanNote.textContent='读取失败：'+error.message;})
          .finally(function(){if(currentAudio()){busy=false;drawCleanup();}});
      });
      [cleanGroup,onlyToday].forEach(function(control){control.addEventListener('change',function(){cleanSelected.clear();drawCleanup();});});
      cleanAll.addEventListener('change',function(){cleanSelected.clear();if(cleanAll.checked)cleanVisible().forEach(function(item){cleanSelected.add(item.path);});drawCleanup();});
      cleanPreview.addEventListener('click',function(){run(true);});
      drawSources();lock();
      if(settings.capabilities.transcribe!==true)configStatus.textContent='转录接口暂不可用；提取和清理仍可使用。';
    }).catch(function(error){if(currentAudio())setError(host,error,function(){renderAudio(host);});});
  }

  function renderOrganize(host) {
    host.replaceChildren();
    setLoading(host, '正在扫描工作目录…');
    Promise.all([
      api('/api/tools/organize/overview'),
      api('/api/tools/organize/preview?limit=100')
    ]).then(function (results) {
      var overview = results[0];
      var preview = results[1];
      host.replaceChildren();
      if (!overview.has_work_dir) {
        host.appendChild(empty('尚未设置工作目录。请先在桌面端「全局设置」中配置工作目录。'));
        return;
      }
      var stats = h('div', { class: 'grid cols-4', style: 'margin-bottom:12px' });
      stats.appendChild(statCard('视频', fmtNumber(overview.files), '工作目录顶层'));
      stats.appendChild(statCard('日期分组', fmtNumber(overview.groups), '按文件名日期'));
      stats.appendChild(statCard('无日期', fmtNumber(overview.no_date), '有视频但无日期'));
      stats.appendChild(statCard('工作目录', overview.work_dir || '-', '仅目录名'));
      host.appendChild(stats);
      host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'muted small' }, overview.note || '')));

      var sources = (overview.sources || []).map(function (item) {
        return item.path;
      });
      var recursive = h('input', {
        type: 'checkbox', checked: !!overview.recursive
      });
      var addInput = h('input', {
        class: 'input grow', placeholder: 'A 端来源文件夹完整路径'
      });
      var addBtn = h('button', { class: 'btn', type: 'button' }, '添加');
      var sourceList = h('div', { class: 'days', style: 'margin-top:8px' });
      var scanBtn = h('button', { class: 'btn', type: 'button' }, '扫描来源');
      var migrateBtn = h('button', {
        class: 'btn primary', type: 'button', disabled: true
      }, '迁移来源视频');
      var scanHost = h('div', { class: 'muted small', style: 'margin-top:6px' });
      var migrateHost = h('div');
      var lastScan = null;
      var savedRecursive = recursive.checked;

      function sourceScope(includeChildren) {
        return '全部 ' + sources.length + ' 个来源 · '
          + (includeChildren ? '含所有层级子文件夹' : '仅扫描来源根目录');
      }

      function setSourceBusy(busy) {
        addBtn.disabled = recursive.disabled = scanBtn.disabled = busy;
        sourceList.querySelectorAll('button').forEach(function (btn) { btn.disabled = busy; });
        migrateBtn.disabled = busy || !lastScan || !lastScan.total;
      }

      function drawSources() {
        sourceList.replaceChildren();
        if (!sources.length) {
          sourceList.appendChild(h('span', { class: 'muted small' },
            '还没有来源文件夹；只整理工作目录时可不填。'));
          migrateBtn.disabled = true;
          return;
        }
        sources.forEach(function (path, index) {
          sourceList.appendChild(h('span', {
            class: 'badge', title: path,
            style: 'max-width:100%;white-space:normal;overflow-wrap:anywhere;border-radius:8px'
          }, (index + 1) + '. ' + path, h('button', {
            class: 'btn mini', type: 'button', style: 'margin-left:6px',
            onclick: function () {
              saveSources(sources.filter(function (item) { return item !== path; }));
            }
          }, '移除')));
        });
      }

      function saveSources(nextSources) {
        lastScan = null;
        scanHost.textContent = '';
        setSourceBusy(true);
        post('/api/tools/organize/sources', {
          sources: nextSources, recursive: recursive.checked
        }).then(function (result) {
          sources = result.sources;
          savedRecursive = recursive.checked = result.recursive;
          drawSources();
          toast('来源设置已保存', 'success');
        }).catch(function (error) {
          recursive.checked = savedRecursive;
          toast('来源保存失败：' + error.message, 'error');
        }).finally(function () { setSourceBusy(false); });
      }

      addBtn.addEventListener('click', function () {
        var path = addInput.value.trim();
        if (!path) {
          toast('请填写来源文件夹完整路径', 'warning');
          return;
        }
        if (sources.indexOf(path) >= 0) {
          toast('该来源已存在', 'info');
          return;
        }
        addInput.value = '';
        saveSources(sources.concat(path));
      });
      recursive.addEventListener('change', function () { saveSources(sources); });
      scanBtn.addEventListener('click', function () {
        if (!sources.length) {
          toast('请先添加 A 端来源文件夹', 'warning');
          return;
        }
        lastScan = null;
        setSourceBusy(true);
        scanHost.textContent = '正在扫描' + sourceScope(recursive.checked) + '…';
        api('/api/tools/organize/sources/scan').then(function (result) {
          if (result.recursive !== recursive.checked) {
            scanHost.textContent = '来源设置已更改，请刷新页面后重新扫描。';
            return;
          }
          lastScan = result;
          var dates = (result.by_date || []).map(function (item) {
            return item.date + '（' + item.count + '）';
          }).slice(0, 8).join('、');
          scanHost.textContent = sourceScope(result.recursive) + ' · 可迁移 ' + fmtNumber(result.total)
            + ' 个视频' + (dates ? '：' + dates : '')
            + (result.no_date ? '；无日期 ' + result.no_date + ' 个按修改时间归组' : '')
            + (result.skipped_total
              ? '；跳过 ' + fmtNumber(result.skipped_total) + ' 个（空文件 / 正在写入 / 已在工作目录）'
              : '');
        }).catch(function (error) {
          scanHost.textContent = '';
          toast('扫描失败：' + error.message, 'error');
        }).finally(function () { setSourceBusy(false); });
      });
      migrateBtn.addEventListener('click', function () {
        if (migrateBtn.disabled) return;
        var total = lastScan ? lastScan.total : 0;
        if (!total) {
          toast('请先扫描来源', 'warning');
          return;
        }
        var names = sources.slice(0, 8).map(function (path, index) {
          var label = path.split(/[\\/]/).filter(Boolean).slice(-2).join('/');
          return (index + 1) + '. ' + label;
        });
        if (sources.length > names.length) names.push('其余 ' + (sources.length - names.length) + ' 个来源见页面列表');
        if (!window.confirm('配置范围  ' + sourceScope(lastScan.recursive) + '\n' + names.join('\n')
          + '\n\n上次扫描可迁移 ' + total + ' 个视频，执行时按最新来源设置重新扫描。\n'
          + '目标工作目录  ' + overview.work_dir + '（按日期归组，无日期按修改时间）\n'
          + '附属文件一起迁移。同名视频自动编号，校验成功后删除来源视频。\n\n确认迁移？')) {
          return;
        }
        lastScan = null;
        setSourceBusy(true);
        // 桌面端也能修改来源，确认期间配置若已变化，先让用户刷新核对。
        api('/api/tools/organize/overview').then(function (current) {
          if (!current.has_work_dir || current.work_dir !== overview.work_dir
              || current.recursive !== recursive.checked || current.sources.length !== sources.length
              || current.sources.some(function (item, index) { return item.path !== sources[index]; })) {
            throw new Error('工作目录或来源设置已变化，请刷新页面后重新扫描。');
          }
          return post('/api/tools/organize/sources/migrate', { confirmed: true });
        }).then(function (data) {
          watchJob(migrateHost, data.job, function (job) {
            var result = job.result || {};
            toast(result.summary || '迁移完成', 'success');
            renderOrganize(host);
          }, {
            onSettled: function (job) {
              setSourceBusy(false);
              if (job.status === 'error') {
                toast('迁移失败：' + (job.error || '未知错误'), 'error');
              }
            }
          });
        }).catch(function (error) {
          setSourceBusy(false);
          toast('迁移失败：' + error.message, 'error');
        });
      });
      drawSources();
      host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title' }, 'A 端来源（可选）'),
        h('div', { class: 'muted small', style: 'margin:4px 0 6px' },
          '扫描列表中的全部来源，将视频迁移到工作目录。'
          + '与桌面端「自动整理」共用同一份来源设置。'),
        h('div', { class: 'toolbar' },
          addInput, addBtn,
          h('label', { class: 'muted small' }, recursive, ' 含子文件夹'),
          h('span', { style: 'flex:1' }), scanBtn, migrateBtn),
        sourceList, scanHost, migrateHost));

      var tableHost = h('div');
      var jobHost = h('div');
      host.appendChild(jobHost);
      host.appendChild(tableHost);
      var groups = preview.groups || [];
      var selected = state.organize.selected;
      var known = new Set(groups.map(function (item) { return item.date; }));
      Array.from(selected).forEach(function (date) {
        if (!known.has(date)) selected.delete(date);
      });
      var runBtn = h('button', {
        class: 'btn primary', type: 'button', disabled: true
      }, '整理选中分组');
      var selectAll = h('input', { type: 'checkbox', title: '全部分组' });
      var selectedLabel = h('span', { class: 'muted small' }, '');
      var running = false;

      function updateButtons() {
        runBtn.disabled = running || selected.size === 0;
        runBtn.textContent = running ? '整理中…' : '整理选中分组';
        selectedLabel.textContent = selected.size
          ? '已选 ' + selected.size + ' 组 · '
            + groups.filter(function (item) {
              return selected.has(item.date);
            }).reduce(function (sum, item) {
              return sum + item.count;
            }, 0) + ' 个视频'
          : '未选择分组';
        selectAll.checked = groups.length > 0
          && selected.size === groups.length;
        selectAll.indeterminate = selected.size > 0
          && selected.size < groups.length;
      }

      if (!groups.length) {
        tableHost.appendChild(empty('工作目录顶层没有可整理的视频。'));
      } else {
        host.appendChild(h('div', { class: 'toolbar' },
          h('label', { class: 'muted small' }, selectAll, ' 全选'),
          selectedLabel, h('span', { style: 'flex:1' }), runBtn));
        var columns = [
          { key: 'date', label: '日期分组' },
          { key: 'count', label: '文件数' },
          { key: 'size', label: '大小' }
        ];
        var rows = sortRows(groups, columns, state.organize);
        var head = h('tr', null, h('th', { style: 'width:36px' }, ''));
        columns.forEach(function (column) {
          var mark = state.organize.order === column.key
            ? (state.organize.asc ? ' ↑' : ' ↓') : '';
          head.appendChild(h('th', {
            class: 'sortable',
            onclick: function () {
              cycleSort(state.organize, column.key);
              renderOrganize(host);
            }
          }, column.label + mark));
        });
        head.appendChild(h('th', null, '文件预览'));
        var body = h('tbody');
        rows.forEach(function (item) {
          var check = h('input', {
            type: 'checkbox', checked: selected.has(item.date)
          });
          check.addEventListener('change', function () {
            if (check.checked) selected.add(item.date);
            else selected.delete(item.date);
            updateButtons();
          });
          body.appendChild(h('tr', null,
            h('td', null, check),
            h('td', null, item.date || '-'),
            h('td', { class: 'num' }, fmtNumber(item.count)),
            h('td', { class: 'num' }, fmtBytes(item.size)),
            h('td', { class: 'muted small' },
              (item.files || []).slice(0, 4).join('、')
              + ((item.files || []).length > 4 ? ' …' : ''))));
        });
        tableHost.appendChild(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, head), body)));
      }
      updateButtons();

      selectAll.addEventListener('change', function () {
        selected.clear();
        if (selectAll.checked) {
          groups.forEach(function (item) { selected.add(item.date); });
        }
        renderOrganize(host);
      });
      runBtn.addEventListener('click', function () {
        if (!selected.size || running) return;
        var dates = Array.from(selected);
        var count = groups.filter(function (item) {
          return selected.has(item.date);
        }).reduce(function (sum, item) {
          return sum + item.count;
        }, 0);
        if (!window.confirm(
          '确认整理\n\n将把 ' + dates.length + ' 个日期分组（共 ' + count
          + ' 个视频）移动到对应的日期文件夹。\n附属文件随视频一起移动；'
          + '无日期的视频不会被移动。\n\n确认继续？')) {
          return;
        }
        running = true;
        updateButtons();
        post('/api/tools/organize/run', {
          dates: dates, confirmed: true
        }).then(function (data) {
          watchJob(jobHost, data.job, function (job) {
            running = false;
            updateButtons();
            var summary = job.result && job.result.summary
              ? job.result.summary : '整理完成';
            toast(summary, 'success');
            selected.clear();
            renderOrganize(host);
          }, {
            onSettled: function (job) {
              running = false;
              updateButtons();
            }
          });
        }).catch(function (error) {
          running = false;
          updateButtons();
          toast('整理失败：' + error.message, 'error');
        });
      });
      if (preview.no_date && preview.no_date.length) {
        var card = h('div', { class: 'card', style: 'margin-top:12px' },
          h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '无日期文件名'));
        var badges = h('div', { class: 'days' });
        preview.no_date.forEach(function (name) {
          badges.appendChild(h('span', { class: 'badge' }, name));
        });
        card.appendChild(badges);
        host.appendChild(card);
      }
      host.appendChild(h('div', { class: 'muted small', style: 'margin-top:8px' },
        preview.note || '只读预览，不会移动或改名。'));
      var sidecarPanel = h('div', { class: 'card', style: 'margin-top:12px' });
      host.appendChild(sidecarPanel);
      renderOrganizeSidecars(sidecarPanel);
    }).catch(function (error) {
      setError(host, error, function () { renderOrganize(host); });
    });
  }

  function renderOrganizeSidecars(panel) {
    var folder = h('select', { class: 'select', 'aria-label': '附属文件日期目录' });
    var target = h('select', { class: 'select', 'aria-label': '合并目标视频', style: 'max-width:100%' });
    var danmaku = h('select', { class: 'select', multiple: true, size: '6',
      'aria-label': '弹幕来源', style: 'width:100%' });
    var timelines = h('select', { class: 'select', multiple: true, size: '6',
      'aria-label': '时间轴来源', style: 'width:100%' });
    var cover = h('input', { type: 'checkbox' });
    var coverLabel = h('span', null, ' 同时复制最新封面');
    var previewBtn = h('button', { class: 'btn', type: 'button' }, '预览合并');
    var mergeBtn = h('button', { class: 'btn primary', type: 'button' }, '确认并合并');
    var refreshBtn = h('button', { class: 'btn', type: 'button' }, '刷新目录');
    var status = h('div', { class: 'muted small', style: 'margin:8px 0' }, '正在读取日期目录…');
    var detail = h('div');
    var jobHost = h('div');
    var receipt = h('div');
    var busy = true;
    var plan = null;
    var revision = 0;
    panel.replaceChildren(
      h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '合并弹幕 / 时间轴'),
      h('div', { class: 'toolbar' }, folder, target, refreshBtn),
      h('div', { class: 'grid cols-2', style: 'margin:8px 0' },
        h('label', { class: 'small' }, '弹幕来源（可多选）', danmaku),
        h('label', { class: 'small' }, '时间轴来源（可多选）', timelines)),
      h('div', { class: 'toolbar' }, h('label', { class: 'check small' }, cover, coverLabel),
        h('span', { style: 'flex:1' }), previewBtn, mergeBtn),
      status, detail, jobHost, receipt);

    function sync() {
      [folder, target, danmaku, timelines, cover, refreshBtn].forEach(function (control) { control.disabled = busy; });
      previewBtn.disabled = busy || !folder.value || !target.value;
      mergeBtn.disabled = busy || !plan;
    }
    function invalidate() {
      revision += 1;
      plan = null;
      detail.replaceChildren();
      sync();
    }
    function selectedNames(select) {
      return Array.from(select.selectedOptions).map(function (option) { return option.value; });
    }
    function drawChoices(select, items, placeholder) {
      select.replaceChildren();
      if (placeholder) select.appendChild(h('option', { value: '' }, placeholder));
      (items || []).forEach(function (item) {
        select.appendChild(h('option', { value: item.name }, item.name + ' · ' + fmtBytes(item.size)));
      });
    }
    function loadCandidates() {
      invalidate();
      var generation = revision;
      drawChoices(target, [], '请选择目标视频');
      drawChoices(danmaku, []);
      drawChoices(timelines, []);
      cover.checked = false;
      if (!folder.value) { busy = false; status.textContent = '选择一个日期目录后读取候选。'; sync(); return; }
      busy = true; sync();
      status.textContent = '正在读取附属文件…';
      api('/api/tools/organize/sidecars/candidates?folder=' + encodeURIComponent(folder.value))
        .then(function (data) {
          if (!panel.isConnected || generation !== revision) return;
          if (data.complete !== true) throw new Error('候选读取不完整，请刷新后重试');
          drawChoices(target, data.videos, '请选择目标视频');
          drawChoices(danmaku, data.danmaku);
          drawChoices(timelines, data.timelines);
          coverLabel.textContent = data.latest_cover ? ' 同时复制最新封面：' + data.latest_cover : ' 同时复制最新封面（当前无可用封面）';
          status.textContent = '请选择目标视频及来源；预览只读，确认后才写入。'
            + (data.rejected ? ' 有 ' + data.rejected + ' 个候选未通过核验，需处理后再合并。' : '');
        }).catch(function (error) {
          if (panel.isConnected && generation === revision) status.textContent = '附属文件读取失败：' + error.message;
        }).finally(function () {
          if (panel.isConnected && generation === revision) { busy = false; sync(); }
        });
    }
    folder.addEventListener('change', loadCandidates);
    [target, danmaku, timelines, cover].forEach(function (control) { control.addEventListener('change', invalidate); });
    refreshBtn.addEventListener('click', loadFolders);
    previewBtn.addEventListener('click', function () {
      if (busy || !folder.value || !target.value) return;
      invalidate();
      var generation = revision;
      busy = true; sync();
      status.textContent = '正在核对来源与合并结果…';
      post('/api/tools/organize/sidecars/preview', { folder: folder.value, target: target.value,
        danmaku: selectedNames(danmaku), timelines: selectedNames(timelines), include_cover: cover.checked })
        .then(function (data) {
          if (!panel.isConnected || generation !== revision) return;
          plan = data;
          detail.replaceChildren();
          (data.outputs || []).forEach(function (output) {
            detail.appendChild(h('div', { class: 'small', style: 'overflow-wrap:anywhere' },
              output.name + ' · ' + fmtBytes(output.bytes) + (output.will_backup ? ' · 同名原件将保留恢复备份' : ' · 新文件')));
          });
          (data.warnings || []).forEach(function (text) { detail.appendChild(h('div', { class: 'muted small' }, text)); });
          status.textContent = '预览有效期 ' + data.expires_in + ' 秒；原始输入保留，已有目标先备份后发布。';
        }).catch(function (error) {
          if (panel.isConnected && generation === revision) { plan = null; status.textContent = '合并预览失败：' + error.message; }
        }).finally(function () {
          if (panel.isConnected && generation === revision) { busy = false; sync(); }
        });
    });
    function showReceipt(job) {
      var result = job.result || {};
      receipt.replaceChildren();
      (result.outputs || []).forEach(function (output) {
        receipt.appendChild(h('div', { class: 'small', style: 'overflow-wrap:anywhere' },
          '已发布：' + output.name + (output.backup ? '；恢复备份：' + output.backup : '')));
      });
      if (result.recovery) receipt.appendChild(h('div', { class: 'small', style: 'overflow-wrap:anywhere' },
        '待核对文件：' + (result.recovery.name || '未知')
        + '；发布状态：' + (result.recovery.published === true ? '已发布' : result.recovery.published === false ? '未发布' : '待核对')
        + '；写后核验：' + (result.recovery.verified === true ? '已通过' : '未通过')
        + (result.recovery.backup ? '；恢复备份：' + result.recovery.backup : '')));
      status.textContent = result.partial ? '未全部完成，已发布文件与恢复备份保留，请核对下列结果。'
        : job.status === 'done' ? '合并完成，输出位于所选日期目录。'
          : job.status === 'cancelled' ? '合并已取消，原始输入保留。' : (job.error || '合并失败，请重新预览后核对。');
    }
    mergeBtn.addEventListener('click', function () {
      if (busy || !plan) return;
      var current = plan;
      if (!window.confirm('合并「' + current.folder + '」中的附属文件？\n\n目标：' + current.target + '\n'
          + (current.outputs || []).map(function (item) { return item.name + (item.will_backup ? '（先备份同名原件）' : ''); }).join('\n')
          + '\n\n原始输入保留。多个输出逐个发布，中途失败会保留已完成部分及恢复备份。')) return;
      plan = null; busy = true; sync();
      post('/api/tools/organize/sidecars/merge', { plan_id: current.plan_id, confirmed: true })
        .then(function (data) {
          watchJob(jobHost, data.job, function () {}, { cancelable: true, onSettled: function (job) {
            if (!panel.isConnected) return;
            busy = false; sync(); showReceipt(job);
          } });
        }).catch(function (error) {
          if (!panel.isConnected) return;
          busy = false; sync(); status.textContent = '合并未能启动：' + error.message;
        });
    });
    function loadFolders() {
      if (busy && folder.options.length) return;
      var previous = folder.value;
      invalidate();
      var generation = revision;
      busy = true; sync();
      status.textContent = '正在读取日期目录…';
      api('/api/tools/organize/sidecars').then(function (data) {
        if (!panel.isConnected || generation !== revision) return;
        if (data.complete !== true) throw new Error('日期目录读取不完整');
        folder.replaceChildren(h('option', { value: '' }, '请选择日期目录'));
        (data.folders || []).forEach(function (item) { folder.appendChild(h('option', { value: item.name }, item.name)); });
        folder.value = previous;
        status.textContent = data.folders && data.folders.length ? '选择日期目录，读取弹幕、时间轴及封面。' : '没有可用日期目录；先完成视频整理后刷新目录。';
      }).catch(function (error) {
        if (panel.isConnected && generation === revision) status.textContent = '日期目录读取失败：' + error.message;
      }).finally(function () {
        if (panel.isConnected && generation === revision) {
          busy = false; sync();
          if (folder.value) loadCandidates();
        }
      });
    }
    loadFolders();
  }

  function renderNamingSettings(panel, onSaved, onRefresh) {
    var fields = {};
    var values = {};
    var readers = {};
    var busy = true;
    var loaded = false;
    var form = h('div');
    var status = h('span', { class: 'muted small' }, '正在读取命名参数…');
    var save = h('button', { class: 'btn primary', type: 'button', disabled: true }, '保存命名参数');
    var reload = h('button', { class: 'btn', type: 'button' }, '刷新文件列表');
    panel.replaceChildren(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '命名参数'), form,
      h('div', { class: 'toolbar', style: 'margin-top:8px' }, status, h('span', { style: 'flex:1' }), reload, save));
    function lock() {
      form.querySelectorAll('input,textarea,button').forEach(function (control) { control.disabled = busy; });
      save.disabled = busy || !loaded;
      reload.disabled = busy;
    }
    function listEditor(initial, spec) {
      var list = initial.slice();
      var box = h('div');
      var rows = h('div');
      var add = h('button', { class: 'btn mini', type: 'button' }, '添加');
      var input = h('input', { class: 'input grow', maxlength: String(spec.max_length || 120), 'aria-label': '新增' + spec.label });
      box.appendChild(rows);
      box.appendChild(h('div', { class: 'toolbar' }, input, add));
      function draw() {
        rows.replaceChildren();
        list.forEach(function (name, index) {
          var text = h('input', { class: 'input grow', value: name, maxlength: String(spec.max_length || 120),
            'aria-label': spec.label + '第' + (index + 1) + '项' });
          text.addEventListener('input', function () { list[index] = text.value; });
          var up = h('button', { class: 'btn mini', type: 'button', title: '上移' }, '↑');
          var down = h('button', { class: 'btn mini', type: 'button', title: '下移' }, '↓');
          var remove = h('button', { class: 'btn mini', type: 'button', title: '移除此项' }, '移除');
          up.addEventListener('click', function () {
            if (busy || index === 0) return;
            var previous = list[index - 1]; list[index - 1] = list[index]; list[index] = previous; draw();
          });
          down.addEventListener('click', function () {
            if (busy || index === list.length - 1) return;
            var next = list[index + 1]; list[index + 1] = list[index]; list[index] = next; draw();
          });
          remove.addEventListener('click', function () { if (!busy) { list.splice(index, 1); draw(); } });
          rows.appendChild(h('div', { class: 'toolbar', style: 'margin-bottom:6px' }, text, up, down, remove));
        });
        lock();
      }
      add.addEventListener('click', function () {
        if (busy) return;
        if (list.length >= (spec.max_items || 128)) { toast('条目已达上限', 'warning'); return; }
        list.push(input.value); input.value = ''; draw();
      });
      draw();
      return { element: box, read: function () { return list.slice(); } };
    }
    function draw() {
      form.replaceChildren(); readers = {};
      var lists = h('div', { class: 'grid cols-3' });
      form.appendChild(lists);
      Object.keys(fields).forEach(function (key) {
        var spec = fields[key];
        var control;
        var label = h('div', { class: 'small', style: 'margin:8px 0' }, spec.label);
        if (spec.type === 'strlist') {
          var editor = listEditor(values[key] || [], spec);
          lists.appendChild(h('div', null, label, editor.element));
          readers[key] = editor.read; return;
        }
        if (spec.type === 'bool') {
          control = h('input', { type: 'checkbox', checked: values[key] === true });
          form.appendChild(h('label', { class: 'check small', style: 'display:block;margin:8px 0' }, control, ' ' + spec.label));
          readers[key] = function () { return control.checked; }; return;
        }
        if (spec.type === 'text') {
          control = h('textarea', { class: 'textarea', rows: '3', style: 'width:100%', 'aria-label': spec.label });
          control.value = values[key] || '';
        } else {
          control = h('input', { class: 'input', value: String(values[key]), 'aria-label': spec.label,
            type: spec.type === 'float' ? 'number' : 'text', min: spec.min, max: spec.max,
            step: spec.step, maxlength: spec.max_length });
        }
        form.appendChild(h('label', { class: 'small', style: 'display:block;margin:8px 0' }, label, control));
        readers[key] = spec.type === 'float' ? function () { return control.value === '' ? null : Number(control.value); }
          : function () { return control.value; };
      });
      lock();
    }
    save.addEventListener('click', function () {
      if (busy) return;
      var payload = {};
      var saved = false;
      Object.keys(readers).forEach(function (key) { payload[key] = readers[key](); });
      busy = true; lock(); status.textContent = '正在保存命名参数…';
      post('/api/tools/rename/settings', payload).then(function (data) {
        if (!panel.isConnected) return;
        fields = data.fields; values = data.values; onSaved(values);
        saved = true;
        status.textContent = '已保存；后缀筛选在刷新文件列表后生效。';
      }).catch(function (error) {
        if (panel.isConnected) status.textContent = '保存失败，已保留当前输入：' + error.message;
      }).finally(function () {
        if (panel.isConnected) { busy = false; if (saved) draw(); else lock(); }
      });
    });
    reload.addEventListener('click', function () { if (!busy) onRefresh(); });
    api('/api/tools/rename/settings').then(function (data) {
      if (!panel.isConnected) return;
      fields = data.fields; values = data.values; onSaved(values); loaded = true; busy = false; draw(); status.textContent = '命名参数已加载';
    }).catch(function (error) {
      if (panel.isConnected) { busy = false; status.textContent = '命名参数读取失败：' + error.message; lock(); }
    });
  }

  function mountRenamePublish(page, results, selected, isCurrent) {
    var info = results[2] || {}, templates = results[3] || {}, categories = results[5] || {};
    var tplItems = templates.items || [], historyData = results[4] || {};
    var initial = Object.assign({}, info.settings || {});
    var active = tplItems.filter(function (item) { return item.name === templates.active; })[0];
    if (active) Object.assign(initial, active.settings || {});
    var panel = h('div', { class: 'card', style: 'margin-bottom:12px' });
    var historyPanel = h('div', { class: 'card', style: 'margin-bottom:12px' });
    var form = h('div'), checks = h('div'), jobHost = h('div'), receipt = h('div', { role: 'status' });
    var status = h('div', { class: 'small', role: 'status', style: 'margin-top:8px;overflow-wrap:anywhere' });
    var tplStatus = h('span', { class: 'muted small' });
    var prechecking = false, uploading = false, saving = false, confirming = false, retrying = false, externalBusy = false;
    var request = 0, plan = null, frozen = null, expiryTimer = null;
    var historyOrder = { order: '', asc: true };
    var historyColumns = [{ key: 'task', label: '任务' }, { key: 'state', label: '状态' }, { key: 'title', label: '标题' }, { key: 'account', label: '账号' }, { key: 'action', label: '操作' }];
    var controls = {};
    function input(key, placeholder, type) {
      var node = h('input', { class: 'input grow', type: type || 'text', 'aria-label': placeholder,
        placeholder: placeholder, value: initial[key] == null ? '' : String(initial[key]) });
      controls[key] = node; return node;
    }
    function line(label, node) { return h('div', { class: 'toolbar', style: 'margin-top:6px' }, h('span', { class: 'muted small' }, label), node); }
    var title = input('title', '标题模板');
    var desc = h('textarea', { class: 'textarea', rows: '2', 'aria-label': '简介模板', placeholder: '简介模板（可留空）' });
    desc.value = initial.desc || ''; controls.desc = desc;
    var tags = input('tags', '标签，逗号分隔（1–12 个）');
    var tid = input('tid', '分区 ID', 'number'); tid.min = '1'; tid.style.width = '100px';
    var category = h('select', { class: 'select', 'aria-label': '账号可用分区' }, h('option', { value: '' }, '选择分区'));
    (categories.items || []).forEach(function (item) { category.appendChild(h('option', { value: String(item.id) }, item.name + '（' + item.id + '）')); });
    category.value = String(initial.tid || '');
    var statement = h('select', { class: 'select', 'aria-label': '创作声明' }); controls.creation_statement = statement;
    (info.statements || []).forEach(function (item) { statement.appendChild(h('option', { value: item.value }, item.label)); });
    statement.value = initial.creation_statement || 'self';
    var season = input('season', '合集名（可留空）');
    var source = input('source', '转载时必填原直播来源链接');
    var date = input('date', '直播日期 YYYYMMDD（可留空）');
    var cover = input('cover', '工作目录内封面相对路径（留空提取首帧）');
    var platform = h('select', { class: 'select', 'aria-label': '投稿来源平台' }, h('option', { value: '抖子' }, '抖音'), h('option', { value: 'B站' }, 'B站'));
    platform.value = initial.platform === 'B站' ? 'B站' : '抖子'; controls.platform = platform;
    var threads = input('threads', '上传并发', 'number'); threads.min = '1'; threads.max = String(info.threads_max || 8); threads.value = String(initial.threads || 3); threads.style.width = '80px';
    var auto = h('input', { type: 'checkbox', checked: initial.auto_publish !== false }); controls.auto_publish = auto;
    var template = h('select', { class: 'select', 'aria-label': '投稿模板' });
    var save = h('button', { class: 'btn', type: 'button' }, '保存设置');
    var saveAs = h('button', { class: 'btn', type: 'button' }, '另存为模板');
    var remove = h('button', { class: 'btn ghost', type: 'button' }, '删除模板');
    var refreshTemplates = h('button', { class: 'btn', type: 'button' }, '刷新模板');
    var selection = h('span', { class: 'muted small' }, '已选 0 个');
    var precheck = h('button', { class: 'btn', type: 'button' }, '预检');
    var upload = h('button', { class: 'btn primary', type: 'button', disabled: true }, '请先预检');
    function busy() { return prechecking || uploading || saving || confirming || retrying || externalBusy; }
    function settings() {
      return { title: title.value.trim(), desc: desc.value, tags: tags.value.trim(), tid: Number(tid.value),
        creation_statement: statement.value, season: season.value.trim(), source: source.value.trim(),
        date: date.value.trim(), cover: cover.value.trim(), auto_publish: auto.checked,
        platform: platform.value, threads: Number(threads.value) };
    }
    function signature() { return JSON.stringify({ paths: Array.from(selected).sort(), settings: settings() }); }
    function revisionReady() { return /^[a-f0-9]{64}$/.test(templates.revision || ''); }
    function readyPlan() { return plan && plan.signature === signature() && Date.now() < plan.until; }
    function invalidate(message) {
      request += 1; plan = null; if (expiryTimer) clearTimeout(expiryTimer);
      checks.replaceChildren(); if (message) status.textContent = message;
    }
    function sync() {
      if (!isCurrent()) return;
      var locked = busy();
      if (locked && !frozen) {
        frozen = [];
        page.querySelectorAll('input,select,textarea,button').forEach(function (node) {
          if (jobHost.contains(node)) return;
          frozen.push({ node: node, disabled: node.disabled }); node.disabled = true;
        });
      } else if (!locked && frozen) {
        frozen.forEach(function (entry) { if (entry.node.isConnected) entry.node.disabled = entry.disabled; }); frozen = null;
      }
      page.querySelectorAll('[data-naming-settings]').forEach(function (node) { node.inert = locked; });
      selection.textContent = '已选 ' + selected.size + ' 个';
      precheck.disabled = locked || !selected.size;
      precheck.textContent = prechecking ? '预检中…' : '预检';
      upload.disabled = locked || !selected.size || !readyPlan();
      upload.textContent = uploading ? '上传中…' : readyPlan() ? (auto.checked ? '确认投稿' : '确认上传') : '请先预检';
      [save, saveAs].forEach(function (node) { node.disabled = locked || !revisionReady(); });
      remove.disabled = locked || !revisionReady() || !template.value;
      template.disabled = locked || !tplItems.length;
      category.disabled = locked || !(categories.items || []).length;
      refreshTemplates.disabled = locked;
    }
    function options(preferred) {
      template.replaceChildren();
      if (!tplItems.length) template.appendChild(h('option', { value: '' }, '（暂无模板）'));
      tplItems.forEach(function (item) { template.appendChild(h('option', { value: item.name }, item.name)); });
      template.value = preferred || templates.active || (tplItems[0] || {}).name || '';
      tplStatus.textContent = revisionReady() ? '' : '模板读取失败或版本不可用，请刷新模板后保存；当前草稿保留。';
      sync();
    }
    function applyTemplate() {
      if (busy()) return;
      var item = tplItems.filter(function (row) { return row.name === template.value; })[0];
      if (!item) return;
      Object.keys(controls).forEach(function (key) {
        var value = (item.settings || {})[key]; if (value == null) return;
        if (key === 'date') return;
        if (key === 'auto_publish') auto.checked = value === true;
        else controls[key].value = value;
      });
      category.value = String(tid.value); invalidate('已载入模板；请重新预检当前选择与设置。'); sync();
    }
    function confirmAction(message, label) {
      return new Promise(function (resolve) {
        var overlay = h('div', { class: 'preview-overlay', role: 'dialog', 'aria-modal': 'true', 'aria-label': label });
        var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
        var accept = h('button', { class: 'btn primary', type: 'button' }, label);
        var content = h('div', { class: 'preview-box', style: 'max-width:600px' },
          h('div', { class: 'preview-caption' }, label),
          h('div', { class: 'small', style: 'padding:12px;white-space:pre-wrap;overflow:auto;overflow-wrap:anywhere' }, message),
          h('div', { class: 'toolbar', style: 'padding:12px;justify-content:flex-end' }, cancel, accept));
        var finished = false, observer;
        function finish(value) { if (finished) return; finished = true; if (observer) observer.disconnect(); overlay.remove(); resolve(value && isCurrent()); }
        cancel.addEventListener('click', function () { finish(false); });
        accept.addEventListener('click', function () { finish(true); });
        overlay.addEventListener('click', function (event) { if (event.target === overlay) finish(false); });
        overlay.addEventListener('keydown', function (event) {
          if (event.key === 'Escape' || event.key === 'Enter') { event.preventDefault(); event.stopPropagation(); if (event.key === 'Escape') finish(false); }
          if (event.key === 'Tab') { event.preventDefault(); (document.activeElement === cancel ? accept : cancel).focus(); }
        });
        overlay.appendChild(content); page.appendChild(overlay); cancel.focus();
        observer = new MutationObserver(function () { if (!overlay.isConnected || !isCurrent()) finish(false); });
        observer.observe(document.body, { childList: true, subtree: true });
      });
    }
    function saveTemplate(action, name) {
      if (busy() || !revisionReady() || !name) return;
      saving = true; invalidate(); sync(); tplStatus.textContent = '正在保存模板…';
      var payload = { name: name, action: action, revision: templates.revision };
      if (action === 'save') payload.settings = settings();
      post('/api/publish/templates', payload).then(function (result) {
        if (!isCurrent()) return;
        templates = result; tplItems = result.items || []; options(result.active);
        tplStatus.textContent = result.summary || '模板已保存';
      }).catch(function (error) {
        if (!isCurrent()) return;
        templates.revision = ''; tplStatus.textContent = '模板保存失败：' + error.message + '。草稿已保留，请刷新模板核对后再保存。';
      }).finally(function () { if (isCurrent()) { saving = false; sync(); } });
    }
    save.addEventListener('click', function () { saveTemplate('save', template.value || '默认模板'); });
    saveAs.addEventListener('click', function () { if (busy()) return; var name = window.prompt('模板名称（同名为覆盖）', template.value || ''); if (name && name.trim()) saveTemplate('save', name.trim()); });
    remove.addEventListener('click', function () {
      if (busy() || !template.value) return;
      var name = template.value; confirming = true; sync();
      confirmAction('删除投稿模板「' + name + '」？当前表单草稿保留。', '删除模板').then(function (accepted) {
        confirming = false; sync(); if (accepted) saveTemplate('delete', name);
      });
    });
    refreshTemplates.addEventListener('click', function () {
      if (busy()) return; saving = true; invalidate(); sync();
      api('/api/publish/templates').then(function (result) {
        if (!isCurrent()) return;
        templates = result; tplItems = result.items || []; options(result.active); tplStatus.textContent = '模板列表已刷新，当前表单草稿保留；不会自动覆盖保存。';
      }).catch(function (error) { if (isCurrent()) { templates.revision = ''; tplStatus.textContent = '模板读取失败：' + error.message; } })
        .finally(function () { if (isCurrent()) { saving = false; sync(); } });
    });
    template.addEventListener('change', applyTemplate);
    category.addEventListener('change', function () { if (!busy() && category.value) { tid.value = category.value; invalidate('分区已修改，请重新预检。'); sync(); } });
    Object.keys(controls).forEach(function (key) {
      ['input', 'change'].forEach(function (event) { controls[key].addEventListener(event, function () { invalidate('选择或设置已修改，请重新预检。'); sync(); }); });
    });
    function renderChecks(data) {
      checks.replaceChildren();
      (data.checks || []).forEach(function (item) { checks.appendChild(h('div', { class: 'small' }, (item.ok ? '通过' : item.fatal ? '阻断' : '提示') + '：' + item.label + (item.detail ? '：' + item.detail : ''))); });
      var meta = data.metadata || {};
      checks.appendChild(h('div', { class: 'small', style: 'margin-top:8px;white-space:pre-wrap;overflow-wrap:anywhere' },
        (meta.title || '') + '\n' + data.parts + ' P · 分区 ' + meta.tid + (meta.tid_name ? '「' + meta.tid_name + '」' : '')
        + ' · 标签 ' + (meta.tag || '') + ' · 共 ' + fmtBytes(data.total_bytes)
        + '\n账号：' + ((data.account || {}).name || '-') + (meta.desc ? '\n简介：' + meta.desc : '')));
    }
    precheck.addEventListener('click', function () {
      if (busy() || !selected.size || !isCurrent()) return;
      invalidate(); var seq = request, sig = signature();
      var payload = { paths: Array.from(selected), settings: settings() };
      prechecking = true; status.textContent = '正在核对文件、账号与投稿信息…'; sync();
      post('/api/publish/precheck', payload).then(function (data) {
        if (!isCurrent() || seq !== request || sig !== signature()) return;
        if (data.ok !== true || !/^[a-f0-9]{64}$/.test(data.plan_id || '') || !(data.expires_in > 0)) throw new Error(data.blocking || '预检未提供有效确认计划');
        plan = { id: data.plan_id, data: data, signature: sig, until: Date.now() + Math.min(300, data.expires_in) * 1000, settings: payload.settings };
        renderChecks(data); status.textContent = '预检通过，确认计划最多 5 分钟有效；选择、设置或文件变化后须重新预检。';
        expiryTimer = setTimeout(function () { if (isCurrent() && plan && plan.signature === sig && Date.now() >= plan.until) { invalidate('预检计划已过期，请重新预检。'); sync(); } }, Math.min(300, data.expires_in) * 1000 + 10);
      }).catch(function (error) { if (isCurrent() && seq === request) status.textContent = '预检失败：' + error.message; })
        .finally(function () { if (isCurrent()) { prechecking = false; sync(); } });
    });
    function showReceipt(job) {
      var data = job.result || {}, stateNames = { published: '已投稿', uploaded: '仅已上传', uncertain: '结果不明，禁止重试', failed: '失败', cancelled: '已取消', submitting: '提交中，禁止重试' };
      receipt.replaceChildren(h('div', { class: 'row-title', style: 'margin-top:8px' }, '本次上传回执'));
      [data.summary || job.error || '', '状态：' + (stateNames[data.state] || data.state || job.status),
        '任务：' + (data.task || '未返回；请先核对任务状态'),
        data.aid ? '稿件 ID：' + data.aid : '', data.bvid ? '稿件编号：' + data.bvid : '',
        '历史核验：' + (data.history_verified === true ? '通过' : '未确认，请核对官方投稿管理，勿直接重试'),
        data.history_recovery ? '历史恢复：' + (typeof data.history_recovery === 'string' ? data.history_recovery : JSON.stringify(data.history_recovery)) : '']
        .filter(Boolean).forEach(function (message) { receipt.appendChild(h('div', { class: 'small', style: 'overflow-wrap:anywhere;white-space:pre-wrap' }, message)); });
      status.textContent = '本次确认已使用。请核对回执与官方投稿管理后再决定后续操作；页面保留当前结果。';
    }
    upload.addEventListener('click', function () {
      if (busy() || !readyPlan()) { status.textContent = '请先预检当前选择与设置。'; return; }
      var chosen = plan, meta = chosen.data.metadata || {}, config = chosen.settings;
      confirming = true; sync();
      confirmAction((config.auto_publish ? '确认上传并向 B站投稿' : '确认仅上传到 B站，本次不提交投稿')
        + '\n\n' + (meta.title || '') + '\n' + chosen.data.parts + ' P · 分区 ' + meta.tid
        + '\n账号：' + ((chosen.data.account || {}).name || '-') + '\n合集：' + (config.season || '不加入合集')
        + '\n标签：' + (meta.tag || '') + '\n来源平台：' + (config.platform === '抖子' ? '抖音' : config.platform)
        + '\n\n将执行真实上传。结果不明时不得自动重试。', config.auto_publish ? '确认投稿' : '确认上传').then(function (accepted) {
        confirming = false;
        if (!accepted) { sync(); return; }
        if (!isCurrent() || plan !== chosen || !readyPlan()) { invalidate('确认期间计划已失效，请重新预检。'); sync(); return; }
        plan = null; request += 1; uploading = true; sync(); receipt.replaceChildren();
        post('/api/publish/upload', { plan_id: chosen.id, confirmed: true }).then(function (result) {
          if (!isCurrent()) return;
          watchJob(jobHost, result.job, function () {}, { cancelable: true, onSettled: function (job) {
            if (!isCurrent()) return; uploading = false; showReceipt(job); sync();
          } });
        }).catch(function (error) { if (isCurrent()) { uploading = false; status.textContent = '上传请求未确认：' + error.message + '。原确认不再复用，请先核对任务与官方投稿管理。'; sync(); } });
      });
    });
    form.appendChild(line('标题模板', title)); form.appendChild(line('简介', desc)); form.appendChild(line('标签', tags));
    form.appendChild(h('div', { class: 'toolbar', style: 'margin-top:6px' }, h('span', { class: 'muted small' }, '账号可用分区'), category,
      h('span', { class: 'muted small' }, '分区 ID'), tid, h('span', { class: 'muted small' }, '创作声明'), statement));
    form.appendChild(h('div', { class: 'toolbar', style: 'margin-top:6px' }, h('span', { class: 'muted small' }, '合集'), season,
      h('span', { class: 'muted small' }, '直播日期'), date));
    form.appendChild(h('div', { class: 'toolbar', style: 'margin-top:6px' }, h('span', { class: 'muted small' }, '来源平台'), platform,
      h('span', { class: 'muted small' }, '上传并发（1–8）'), threads, h('label', { class: 'check small' }, auto, ' 上传后自动投稿')));
    form.appendChild(line('原直播来源', source)); form.appendChild(line('封面', cover));
    form.appendChild(h('div', { class: 'toolbar', style: 'margin-top:6px' }, h('span', { class: 'muted small' }, '投稿模板'), template, save, saveAs, remove, refreshTemplates));
    form.appendChild(tplStatus);
    form.appendChild(h('div', { class: 'toolbar', style: 'margin-top:8px' }, selection, h('span', { style: 'flex:1' }), precheck, upload));
    panel.appendChild(h('div', { class: 'row-title' }, 'B站投稿上传')); panel.appendChild(form);
    [info._error && '投稿信息读取失败：' + info._error, categories._error && '分区读取失败：' + categories._error + '。可手填，服务端预检仍会核对账号可用分区。']
      .filter(Boolean).forEach(function (message) { panel.appendChild(h('div', { class: 'small', role: 'status' }, message)); });
    panel.appendChild(status); panel.appendChild(checks); panel.appendChild(jobHost); panel.appendChild(receipt); page.appendChild(panel);
    var historyHost = h('div'), historyRefresh = h('button', { class: 'btn', type: 'button' }, '刷新历史');
    historyPanel.appendChild(h('div', { class: 'toolbar' }, h('span', { class: 'row-title' }, '投稿历史'), h('span', { style: 'flex:1' }), historyRefresh));
    historyPanel.appendChild(historyHost); page.appendChild(historyPanel);
    function drawHistory() {
      historyHost.replaceChildren();
      if (historyData._error) { historyHost.appendChild(h('div', { class: 'small', role: 'status' }, '投稿历史读取失败：' + historyData._error + '。请刷新历史核对。')); return; }
      var rows = sortRows(historyData.items || [], historyColumns, historyOrder), body = h('tbody');
      var names = { published: '已投稿', uploaded: '已上传', uploading: '上传中', submitting: '提交中', uncertain: '结果不明', failed: '失败' };
      rows.forEach(function (row) {
        var action = h('td');
        if (row.can_retry === true && ['failed', 'uploaded'].indexOf(row.state) >= 0 && /^[a-f0-9]{64}$/.test(row.task || '')) {
          var retry = h('button', { class: 'btn mini', type: 'button' }, '允许重试');
          retry.addEventListener('click', function () {
            if (busy()) return; confirming = true; sync();
            confirmAction('任务：' + row.task + '\n标题：' + (row.title || '-') + '\n请先核对 B站投稿管理没有相同稿件，再允许重试。此操作不会自动上传。', '允许重试').then(function (accepted) {
              confirming = false; if (!accepted) { sync(); return; }
              retrying = true; invalidate(); sync();
              post('/api/publish/history/retry', { task: row.task, confirmed: true }).then(function (data) {
                if (isCurrent()) { status.textContent = data.summary || '已允许重试；重新预检后才能上传。'; retry.disabled = true; }
              }).catch(function (error) { if (isCurrent()) status.textContent = '重试设置失败：' + error.message; })
                .finally(function () { if (isCurrent()) { retrying = false; sync(); } });
            });
          }); action.appendChild(retry);
        }
        body.appendChild(h('tr', null, h('td', { class: 'ellipsis', title: row.task || '' }, row.task || '-'), h('td', null, names[row.state] || row.state || '-'),
          h('td', { class: 'ellipsis', title: row.title || '' }, row.title || '-'), h('td', { class: 'ellipsis' }, row.account || '-'), action));
      });
      if (!rows.length) historyHost.appendChild(empty('暂无投稿历史。'));
      else {
        var head = h('tr');
        historyColumns.forEach(function (column) {
          head.appendChild(h('th', { class: column.key === 'action' ? '' : 'sortable',
            onclick: function () { if (!busy() && column.key !== 'action') { cycleSort(historyOrder, column.key); drawHistory(); } }
          }, column.label + (historyOrder.order === column.key ? historyOrder.asc ? ' ↑' : ' ↓' : '')));
        });
        var wrap = h('div', { class: 'table-wrap' }, h('table', { class: 'db-table', style: 'min-width:0;table-layout:fixed;width:100%' }, h('thead', null, head), body));
        var footer = h('div', { class: 'toolbar', style: 'margin-top:8px' });
        historyHost.appendChild(wrap); historyHost.appendChild(footer);
        columnTools(wrap.querySelector('table'), footer, historyColumns, rows, []);
      }
      historyHost.appendChild(h('div', { class: 'muted small', style: 'margin-top:6px' }, historyData.note || '已投稿、提交中和结果不明均禁止重试；只对服务端明确允许的失败或仅上传任务开放。'));
    }
    historyRefresh.addEventListener('click', function () {
      if (busy()) return; retrying = true; sync();
      api('/api/publish/history').then(function (data) { if (isCurrent()) { historyData = data; drawHistory(); } })
        .catch(function (error) { if (isCurrent()) { historyData = { _error: error.message }; drawHistory(); } })
        .finally(function () { if (isCurrent()) { retrying = false; sync(); } });
    });
    page.addEventListener('click', function (event) {
      if (busy() && !panel.contains(event.target) && !historyPanel.contains(event.target) && !event.target.closest('.preview-overlay')) { event.preventDefault(); event.stopImmediatePropagation(); }
    }, true);
    options(); drawHistory(); sync();
    return { isBusy: busy, checksHost: checks, precheckBtn: precheck,
      setExternalBusy: function (value) { externalBusy = value === true; if (externalBusy) invalidate(); sync(); },
      changed: function () { invalidate('选择或设置已修改，请重新预检。'); sync(); },
      setPaths: function (paths) { if (busy()) return; selected.clear(); paths.forEach(function (path) { selected.add(path); }); invalidate(); sync(); } };
  }


  function renderRename(host) {
    var generation = (host._renameGeneration || 0) + 1;
    host._renameGeneration = generation;
    function currentRename() { return host.isConnected && host._renameGeneration === generation && state.route === 'rename'; }
    host.replaceChildren();
    setLoading(host, '正在读取工作目录…');
    api('/api/tools/rename/overview').then(function (overview) {
      if (!currentRename()) return null;
      return Promise.all([
        Promise.resolve(overview),
        overview.has_work_dir
          ? api('/api/tools/rename/preview?limit=300')
          : Promise.resolve({ items: [], total: 0, truncated: false }),
        api('/api/publish/overview').catch(function (error) { return { _error: error.message }; }),
        api('/api/publish/templates').catch(function (error) { return { _error: error.message }; }),
        api('/api/publish/history').catch(function (error) { return { _error: error.message }; }),
        api('/api/publish/categories').catch(function (error) { return { _error: error.message }; }),
        api('/api/tools/rename/post-settings').catch(function (error) { return { _error: error.message }; })
      ]);
    }).then(function (results) {
      if (!results || !currentRename()) return;
      var overview = results[0];
      var preview = results[1];
      var publishInfo = results[2] || {};
      var templateInfo = results[3] || {};
      var historyInfo = results[4] || {};
      var categoryInfo = results[5] || null;
      var namingPostAuto = !!(results[6] && results[6].auto_upload === true);
      host.replaceChildren();
      if (!overview.has_work_dir) {
        host.appendChild(empty('尚未设置工作目录，仍可先配置并保存投稿模板；视频准备好后再设置工作目录。'));
      }
      var stats = h('div', { class: 'grid cols-4', style: 'margin-bottom:12px' });
      stats.appendChild(statCard('视频', (overview.total_is_lower_bound ? '至少 ' : '') + fmtNumber(overview.files), '本次安全识别'));
      stats.appendChild(statCard('已标准命名', fmtNumber(overview.standard), '日期_时间_前缀'));
      stats.appendChild(statCard('待命名', fmtNumber(overview.nonstandard), '点击右侧「命名」'));
      stats.appendChild(statCard('已列出', fmtNumber(preview.items.length),
        preview.truncated ? '本次前 ' + preview.items.length + ' 个' : '本次全部'));
      host.appendChild(stats);
      if (overview.limited || preview.limited) host.appendChild(h('div', { class: 'card small', role: 'status', style: 'margin-bottom:12px' },
        '扫描未完成：数量是已安全识别的下界；受保护或无法核验的项目已排除。请缩小工作目录后刷新，不代表其余文件不存在。'));
      host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'muted small' }, overview.note || '')));
      var namingSettingsPanel = h('div', { class: 'card', 'data-naming-settings': 'true', style: 'margin-bottom:12px' });
      host.appendChild(namingSettingsPanel);
      renderNamingSettings(namingSettingsPanel, function (values) {
        overview.accounts = values.account_list;
        overview.types = values.live_types;
        overview.platforms = values.platform_list;
        overview.copyright_enabled = values.append_extra_info;
        overview.copyright_text = values.extra_info;
      }, function () { renderRename(host); });
      var postSwitch = h('input', { type: 'checkbox', checked: namingPostAuto, disabled: !results[6] });
      var postStatus = h('span', { class: 'muted small' }, results[6] ? '' : '完成后投稿设置读取失败，请刷新重试');
      namingSettingsPanel.appendChild(h('div', { class: 'toolbar', style: 'margin-top:8px' },
        h('label', { class: 'check small' }, postSwitch, ' 本文件夹命名完成后进入投稿预检'), postStatus));
      postSwitch.addEventListener('change', function () {
        postSwitch.disabled = true; postStatus.textContent = '正在保存…';
        post('/api/tools/rename/post-settings', { auto_upload: postSwitch.checked }).then(function (data) {
          if (!host.isConnected) return;
          namingPostAuto = data.auto_upload === true; postSwitch.checked = namingPostAuto;
          postStatus.textContent = '已保存；实际上传仍需预检和确认';
        }).catch(function (error) {
          if (host.isConnected) { postSwitch.checked = namingPostAuto; postStatus.textContent = '设置保存失败：' + error.message; }
        }).finally(function () { if (host.isConnected) postSwitch.disabled = false; });
      });
      if (overview.has_work_dir && !preview.items.length) {
        host.appendChild(empty('工作目录下没有可预览的视频，仍可先配置并保存投稿模板。'));
      }

      var jobHost = h('div');
      host.appendChild(jobHost);
      var renameReceipt = h('div');
      host.appendChild(renameReceipt);

      var selected = new Set();
      var publishing = mountRenamePublish(host, results, selected, currentRename);
      var checksHost = publishing.checksHost;
      var precheckBtn = publishing.precheckBtn;
      function syncPublish() { publishing.changed(); }

      function openRenameForm(item) {
        if (!currentRename() || publishing.isBusy()) return;
        var overlay = h('div', { class: 'preview-overlay' });
        var box = h('div', { class: 'preview-box', style: 'max-width:520px' });
        var caption = h('div', { class: 'preview-caption' },
          h('span', { class: 'ellipsis' }, item.name),
          h('button', { class: 'btn', type: 'button' }, '关闭'));
        var closeBtn = caption.lastChild;
        var form = h('div', { style: 'padding:14px; overflow:auto' });
        var running = false;

        var accountSel = h('select', { class: 'select', style: 'width:100%' });
        (overview.accounts || []).forEach(function (name) {
          accountSel.appendChild(h('option', { value: name }, name));
        });
        var typeBoxes = [];
        var typeRow = h('div', { class: 'row-files', style: 'margin-top:4px' });
        (overview.types || []).forEach(function (name) {
          var box = h('input', { type: 'checkbox' });
          typeBoxes.push({ name: name, box: box });
          typeRow.appendChild(h('label', {
            class: 'muted small', style: 'margin:2px 6px'
          }, box, ' ' + name));
        });
        var danmuBox = h('input', { type: 'checkbox' });
        var platformSel = h('select', { class: 'select' });
        platformSel.appendChild(h('option', { value: '' }, '不标平台'));
        (overview.platforms || []).forEach(function (name) {
          platformSel.appendChild(h('option', { value: name }, name));
        });
        if (item.platform) {
          var label = { douyin: '抖音', bilibili: 'B站', weibo: '微博',
            kuaishou: '快手', xiaohongshu: '小红书' }[item.platform];
          if (label) platformSel.value = label;
        }
        var titleEntry = h('input', {
          class: 'input', style: 'width:100%',
          value: item.title && item.title !== '无标题' ? item.title : ''
        });
        var titleMode = h('select', { class: 'select', 'aria-label': '命名标题模式' },
          h('option', { value: 'none' }, '不保留标题'),
          h('option', { value: 'auto' }, '使用提取标题'),
          h('option', { value: 'manual' }, '自定义标题'));
        titleEntry.disabled = true;
        titleMode.addEventListener('change', function () { titleEntry.disabled = running || titleMode.value !== 'manual'; });
        var endDate = h('input', { class: 'input', type: 'date', 'aria-label': '录制结束日期' });
        var copyrightText = String(overview.copyright_text || '');
        var copyrightBox = h('input', {
          type: 'checkbox',
          checked: !!overview.copyright_enabled && !!copyrightText
        });
        if (!copyrightText) copyrightBox.disabled = true;
        var resultLine = h('div', { class: 'muted small', style: 'margin-top:8px' });
        var submit = h('button', { class: 'btn primary', type: 'button' }, '预览并改名');

        function chosenTypes() {
          return typeBoxes.filter(function (entry) {
            return entry.box.checked;
          }).map(function (entry) { return entry.name; });
        }

        submit.addEventListener('click', function () {
          if (running) return;
          var account = accountSel.value;
          var types = chosenTypes();
          if (!account) { resultLine.textContent = '请选择直播账户'; return; }
          if (!types.length) { resultLine.textContent = '请至少选择一种直播类型'; return; }
          var title = titleEntry.value.trim();
          running = true; publishing.setExternalBusy(true);
          form.querySelectorAll('input,select,button').forEach(function (control) { control.disabled = true; });
          submit.textContent = '正在核对命名…';
          post('/api/tools/rename/preview', {
            path: item.path, account: account, types: types,
            danmu: danmuBox.checked, platform: platformSel.value,
            title: title, title_mode: titleMode.value, end_date: endDate.value, copyright: copyrightBox.checked
          }).then(function (plan) {
            if (!overlay.isConnected) return null;
            if (!window.confirm('确认按服务器预览改名？\n\n' + plan.file + ' →\n' + plan.new_name
                + '\n目录：' + (plan.folder || '工作目录') + ' → ' + (plan.new_folder || '工作目录')
                + '\n' + (plan.companions || []).map(function (row) { return row.from + ' → ' + row.to; }).join('\n')
                + '\n' + (plan.warnings || []).join('\n')
                + '\n\n多项逐个执行；中途失败保留已执行步骤及恢复备份。确认继续？')) return null;
            return post('/api/tools/rename/execute', { plan_id: plan.plan_id, confirmed: true });
          }).then(function (data) {
            if (!data) { unlock(); return; }
            watchJob(jobHost, data.job, function () {}, { cancelable: true, onSettled: function (job) {
              if (!currentRename()) return;
              publishing.setExternalBusy(false);
              var result = job.result || {};
              var message = result.partial ? '命名未全部完成，请核对已执行步骤与恢复备份' : (result.message || job.error || (job.status === 'done' ? '命名完成' : job.status === 'cancelled' ? '命名已取消' : '命名失败'));
              resultLine.textContent = message;
              if (host.isConnected) {
                renameReceipt.replaceChildren(h('div', { class: 'row-title', style: 'margin:8px 0' }, message));
                (result.changes || []).forEach(function (row) { renameReceipt.appendChild(h('div', { class: 'small', style: 'overflow-wrap:anywhere' }, row.from + ' → ' + row.to)); });
                (result.outputs || []).forEach(function (row) { if (row.backup) renameReceipt.appendChild(h('div', { class: 'small', style: 'overflow-wrap:anywhere' }, '恢复备份：' + row.backup)); });
                if (result.recovery) renameReceipt.appendChild(h('div', { class: 'small', style: 'overflow-wrap:anywhere' }, '待核对步骤：' + (result.recovery.name || '')
                  + '；发布状态：' + (result.recovery.published === true ? '已发布' : result.recovery.published === false ? '未发布' : '待核对')
                  + '；写后核验：' + (result.recovery.verified === true ? '已通过' : '未通过')
                  + (result.recovery.backup ? '；恢复备份：' + result.recovery.backup : '')));
                var completion = result.completion || {};
                if (job.status === 'done' && completion.complete === true && completion.ready === true && completion.paths && completion.paths.length) {
                  var handoff = h('button', { class: 'btn', type: 'button' }, '进入投稿预检');
                  function enterPublish() {
                    if (publishing.isBusy()) return;
                    publishing.setPaths(completion.paths); overlay.remove();
                    checksHost.scrollIntoView({ block: 'center' }); precheckBtn.click();
                  }
                  handoff.addEventListener('click', enterPublish); renameReceipt.appendChild(handoff);
                  if (namingPostAuto) enterPublish();
                } else if (job.status === 'done' && namingPostAuto) renameReceipt.appendChild(h('div', { class: 'muted small' }, '该目录尚未确认全部命名完成，请刷新文件列表核对。'));
              }
              unlock();
            } });
          }).catch(function (error) {
            unlock();
            resultLine.textContent = '改名失败：' + error.message;
          });
        });
        function unlock() {
          running = false; publishing.setExternalBusy(false);
          form.querySelectorAll('input,select,button').forEach(function (control) { control.disabled = false; });
          titleEntry.disabled = titleMode.value !== 'manual'; copyrightBox.disabled = !copyrightText;
          submit.textContent = '预览并改名';
        }

        closeBtn.addEventListener('click', function () { overlay.remove(); });
        overlay.addEventListener('click', function (event) {
          if (event.target === overlay) overlay.remove();
        });

        form.appendChild(h('div', { class: 'muted small' }, '直播账户'));
        form.appendChild(accountSel);
        form.appendChild(h('div', { class: 'muted small', style: 'margin-top:10px' }, '直播类型（可多选）'));
        form.appendChild(typeRow);
        form.appendChild(h('label', { class: 'muted small', style: 'margin-top:10px; display:block' },
          danmuBox, ' 有弹幕'));
        form.appendChild(h('div', { class: 'muted small', style: 'margin-top:10px' }, '平台'));
        form.appendChild(platformSel);
        form.appendChild(h('div', { class: 'toolbar', style: 'margin-top:10px' },
          h('label', { class: 'small' }, '标题 ', titleMode),
          h('label', { class: 'small' }, '结束日期（留空自动推算） ', endDate)));
        form.appendChild(titleEntry);
        form.appendChild(h('label', {
          class: 'muted small', style: 'margin-top:10px; display:block'
        }, copyrightBox, ' 写入版权标签'));
        form.appendChild(h('div', { class: 'muted small' },
          copyrightText
            ? ('附加信息：' + copyrightText)
            : '尚未配置版权附加信息，可在本页命名参数中填写并保存。'));
        form.appendChild(resultLine);
        var footer = h('div', { style: 'margin-top:12px; text-align:right' });
        footer.appendChild(submit);
        form.appendChild(footer);
        box.appendChild(caption);
        box.appendChild(form);
        overlay.appendChild(box);
        document.body.appendChild(overlay);
      }

      var columns = [
        { key: 'name', label: '文件名' },
        { key: 'platform', label: '平台' },
        { key: 'date', label: '日期' },
        { key: 'time', label: '时间' },
        { key: 'title', label: '提取标题' },
        { key: 'standard', label: '已标准命名', bool: true }
      ];
      var rows = sortRows(preview.items, columns, state.rename);
      var head = h('tr', null, h('th', { style: 'width:32px' }, ''));
      columns.forEach(function (column) {
        var mark = state.rename.order === column.key
          ? (state.rename.asc ? ' ↑' : ' ↓') : '';
        head.appendChild(h('th', {
          class: 'sortable',
          onclick: function () {
            if (!currentRename() || publishing.isBusy()) return;
            cycleSort(state.rename, column.key);
            renderRename(host);
          }
        }, column.label + mark));
      });
      head.appendChild(h('th', null, '操作'));
      var body = h('tbody');
      rows.forEach(function (item) {
        var actionCell = h('td', null);
        if (!item.standard) {
          var renameBtn = h('button', { class: 'btn', type: 'button' }, '命名');
          renameBtn.addEventListener('click', function () {
            openRenameForm(item);
          });
          actionCell.appendChild(renameBtn);
        } else {
          actionCell.appendChild(h('span', { class: 'muted small' }, '—'));
        }
        var check = h('input', {
          type: 'checkbox', disabled: !item.standard,
          title: item.standard ? '' : '先标准命名后才能投稿'
        });
        check.addEventListener('change', function () {
          if (!item.path || publishing.isBusy() || !currentRename()) return;
          if (check.checked) selected.add(item.path);
          else selected.delete(item.path);
          syncPublish();
        });
        body.appendChild(h('tr', null,
          h('td', null, check),
          h('td', { class: 'ellipsis' }, item.name || '-'),
          h('td', null, item.platform ? platformLabel(item.platform) : '-'),
          h('td', null, item.date || '-'),
          h('td', null,
            item.time && item.time !== '00-00-00' ? item.time : '-'),
          h('td', { class: 'ellipsis', title: item.title || '' },
            item.title || '-'),
          h('td', null, item.standard ? '是' : '否'),
          actionCell));
      });
      if (preview.items.length) {
        host.appendChild(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, head), body)));
        host.appendChild(h('div', { class: 'muted small', style: 'margin-top:8px' },
          preview.note || '点击「命名」生成标准文件名。'));
      }
      syncPublish();
    }).catch(function (error) {
      if (currentRename()) setError(host, error, function () { renderRename(host); });
    });
  }

  function renderVideo(host) {
    host.replaceChildren();
    setLoading(host, '正在读取工作目录…');
    api('/api/tools/video/overview').then(function (overview) {
      if (!overview.has_work_dir) {
        host.replaceChildren();
        host.appendChild(empty('尚未设置工作目录。请先在桌面端「全局设置」中配置工作目录。'));
        return null;
      }
      return api('/api/tools/video/sources?limit=300').then(function (sources) {
        return { overview: overview, sources: sources };
      });
    }).then(function (results) {
      if (!results) return;
      var overview = results.overview;
      var sources = results.sources;
      host.replaceChildren();
      var stats = h('div', { class: 'grid cols-4', style: 'margin-bottom:12px' });
      stats.appendChild(statCard('视频', fmtNumber(sources.total), '工作目录内'));
      stats.appendChild(statCard('输出格式', overview.output_extension || '-', '桌面端配置'));
      stats.appendChild(statCard('已列出', fmtNumber(sources.items.length),
        sources.truncated ? '仅前 300 个' : '全部'));
      stats.appendChild(statCard('处理方式', '只生成新文件', '不覆盖已有文件'));
      host.appendChild(stats);
      host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'muted small' }, overview.note || '')));
      if (!sources.items.length) {
        host.appendChild(empty('工作目录下没有可操作的视频。'));
        return;
      }

      var selected = state.video.selected;
      var known = new Set(sources.items.map(function (item) { return item.path; }));
      Array.from(selected).forEach(function (path) {
        if (!known.has(path)) selected.delete(path);
      });

      var selectedLabel = h('span', { class: 'muted small' });
      var selectAll = h('input', { type: 'checkbox' });
      var rescan = h('button', { class: 'btn', type: 'button' }, '刷新');
      host.appendChild(h('div', { class: 'toolbar' },
        h('label', { class: 'muted small' }, selectAll, ' 全选'),
        selectedLabel, h('span', { style: 'flex:1' }), rescan));

      var listHost = h('div');
      var previewVideo = h('video', {
        controls: true, preload: 'metadata', class: 'video-preview'
      });
      var previewNote = h('div', { class: 'muted small', style: 'margin-top:6px' },
        '勾选 1 个视频即可预览（拖动进度按需加载）。MKV / AVI 等浏览器不支持的格式可能无法播放，请用桌面端。');
      var previewHost = h('div', {
        class: 'card video-preview-card', style: 'margin-top:12px;display:none', tabindex: '0',
        'aria-label': '视频预览与片段标记'
      }, previewVideo, previewNote);
      var opHost = h('div', { class: 'card video-operations', style: 'margin-top:12px' });
      var jobHost = h('div');
      var resultHost = h('div');
      host.appendChild(listHost);
      host.appendChild(previewHost);
      host.appendChild(opHost);
      host.appendChild(jobHost);
      host.appendChild(resultHost);
      previewVideo.addEventListener('error', function () {
        if (!previewVideo.getAttribute('src')) return;
        previewNote.textContent = '该视频格式浏览器无法播放，请在桌面端预览。';
      });

      var running = false;
      var actionRefreshers = [];
      var cutDrafts = {};
      var emptyCutDraft = { text: '', pendingStart: null, selected: -1,
        drafts: [], selectedDraft: -1 };
      var cutEditorRefresh = null;
      var previewDurationMs = 0;
      var rangeLayer = h('div', { class: 'video-time-ranges', 'aria-hidden': 'true' });
      var seek = h('input', {
        class: 'video-seek', type: 'range', min: '0', max: '0', step: '1',
        value: '0', disabled: true, 'aria-label': '视频时间轴'
      });
      var timeTrack = h('div', { class: 'video-time-track' }, rangeLayer, seek);
      var currentTimeLabel = h('span', { class: 'video-time-label' }, '00:00:00.000');
      var durationLabel = h('span', { class: 'video-time-label' }, '00:00:00.000');
      var markStartBtn = h('button', { class: 'btn', type: 'button' }, '标记开始');
      var markEndBtn = h('button', { class: 'btn', type: 'button' }, '标记结束');
      var removeSegmentBtn = h('button', { class: 'btn', type: 'button' }, '删除选中片段');
      var deleteStartBtn = h('button', { class: 'btn', type: 'button' }, '删除起点');
      var deleteEndBtn = h('button', { class: 'btn', type: 'button' }, '删除终点');
      var clearSegmentsBtn = h('button', { class: 'btn ghost', type: 'button' }, '清除标记');
      var markHint = h('span', { class: 'muted small video-mark-hint' });
      var pointMenu = h('div', { class: 'video-point-menu', role: 'menu', hidden: true });
      previewHost.insertBefore(h('div', { class: 'video-timebar' },
        currentTimeLabel, timeTrack, durationLabel), previewNote);
      previewHost.insertBefore(h('div', { class: 'toolbar video-mark-actions' },
        markStartBtn, markEndBtn), previewNote);
      previewHost.insertBefore(h('div', { class: 'toolbar video-point-actions' },
        deleteStartBtn, deleteEndBtn, removeSegmentBtn, clearSegmentsBtn), previewNote);
      previewHost.insertBefore(markHint, previewNote);
      previewHost.appendChild(pointMenu);

      function videoClock(ms) {
        var total = Math.max(0, Math.round(Number(ms) || 0));
        var hours = Math.floor(total / 3600000);
        var minutes = Math.floor((total % 3600000) / 60000);
        var seconds = ((total % 60000) / 1000).toFixed(3);
        return String(hours).padStart(2, '0') + ':'
          + String(minutes).padStart(2, '0') + ':'
          + (Number(seconds) < 10 ? '0' : '') + seconds;
      }

      function currentCutDraft() {
        var paths = selectedPaths();
        if (paths.length !== 1) return emptyCutDraft;
        if (!cutDrafts[paths[0]]) {
          cutDrafts[paths[0]] = { text: '', pendingStart: null, selected: -1,
            drafts: [], selectedDraft: -1 };
        }
        return cutDrafts[paths[0]];
      }

      function currentCutRows() {
        var text = currentCutDraft().text;
        if (!text.trim()) return [];
        try { return parseSegments(text); } catch (_error) { return []; }
      }

      function refreshMarkers() {
        var draft = currentCutDraft();
        var rows = currentCutRows();
        var one = selected.size === 1;
        var hasDuration = one && previewDurationMs > 0;
        var position = Math.max(0, Number(seek.value) || 0);
        currentTimeLabel.textContent = videoClock(position);
        durationLabel.textContent = videoClock(previewDurationMs);
        seek.disabled = !hasDuration;
        markStartBtn.disabled = running || !hasDuration;
        markEndBtn.disabled = running || !hasDuration;
        var partial = draft.drafts[draft.selectedDraft];
        var complete = rows[draft.selected];
        var pending = draft.selected === -2 && draft.pendingStart !== null;
        removeSegmentBtn.disabled = running || !one || (!partial && !complete && !pending);
        deleteStartBtn.disabled = running || !one
          || (partial ? partial.start === null : (!complete && !pending));
        deleteEndBtn.disabled = running || !one
          || (partial ? partial.end === null : !complete);
        clearSegmentsBtn.disabled = running || !one
          || (!draft.text && draft.pendingStart === null && !draft.drafts.length);
        markHint.textContent = draft.pendingStart === null
          ? '按当前播放指针标记；未标记开始时，从 00:00:00.000 开始。'
          : '开始 ' + videoClock(draft.pendingStart) + ' · 移动指针后标记结束';
        rangeLayer.replaceChildren();
        if (!hasDuration) return;
        rows.forEach(function (row, index) {
          var start = Math.min(100, Math.max(0, row[0] / previewDurationMs * 100));
          var end = Math.min(100, Math.max(0, row[1] / previewDurationMs * 100));
          rangeLayer.appendChild(h('span', {
            class: 'video-time-range' + (index === draft.selected ? ' is-selected' : ''),
            style: 'left:' + start + '%;width:' + Math.max(0, end - start) + '%'
          }));
        });
        draft.drafts.forEach(function (item, index) {
          var point = item.start !== null ? item.start : item.end;
          if (point === null) return;
          rangeLayer.appendChild(h('span', {
            class: 'video-draft-point' + (index === draft.selectedDraft ? ' is-selected' : ''),
            style: 'left:' + Math.min(100, Math.max(0, point / previewDurationMs * 100)) + '%'
          }));
        });
        if (draft.pendingStart !== null) {
          rangeLayer.appendChild(h('span', {
            class: 'video-time-pending',
            style: 'left:' + Math.min(100, Math.max(0,
              draft.pendingStart / previewDurationMs * 100)) + '%'
          }));
        }
      }

      function refreshCutDraft() {
        pointMenu.hidden = true;
        refreshMarkers();
        if (cutEditorRefresh) cutEditorRefresh();
      }

      function writeCutRows(draft, rows, selectedRow) {
        rows.sort(function (a, b) { return a[0] - b[0] || a[1] - b[1]; });
        draft.text = rows.map(function (row) {
          return videoClock(row[0]) + '-' + videoClock(row[1]);
        }).join('\n');
        draft.selected = selectedRow
          ? rows.findIndex(function (row) { return row[0] === selectedRow[0] && row[1] === selectedRow[1]; })
          : -1;
      }

      function promoteCutDraft(draft, index) {
        var item = draft.drafts[index];
        if (!item || item.start === null || item.end === null) return;
        if (item.end <= item.start) {
          toast('结束时间必须大于开始时间，请调整端点后重试', 'warning');
          return;
        }
        var row = [item.start, item.end];
        var rows;
        try { rows = draft.text.trim() ? parseSegments(draft.text) : []; }
        catch (error) { toast(error.message, 'warning'); return; }
        rows.push(row);
        draft.drafts.splice(index, 1);
        draft.selectedDraft = -1;
        writeCutRows(draft, rows, row);
      }

      function markEndpoint(endpoint) {
        if (running || selected.size !== 1 || previewDurationMs <= 0) return;
        var draft = currentCutDraft();
        var position = Number(seek.value) || 0;
        if (draft.selectedDraft >= 0) {
          var item = draft.drafts[draft.selectedDraft];
          if (!item) { draft.selectedDraft = -1; return; }
          var previous = item[endpoint];
          item[endpoint] = position;
          if (item.start !== null && item.end !== null && item.end <= item.start) {
            item[endpoint] = previous;
            toast('结束时间必须大于开始时间，请调整端点后重试', 'warning');
            return;
          }
          promoteCutDraft(draft, draft.selectedDraft);
        } else if (endpoint === 'start') {
          draft.selected = -2;
          draft.pendingStart = position;
        } else {
          if (draft.pendingStart === null && draft.drafts.length) {
            toast('先在片段列表选中待补标记，再补另一端', 'warning');
            return;
          }
          var start = draft.pendingStart === null ? 0 : draft.pendingStart;
          if (position <= start) {
            toast('结束时间必须大于开始时间，请移动播放指针后重试', 'warning');
            return;
          }
          var nextRows;
          try { nextRows = draft.text.trim() ? parseSegments(draft.text) : []; }
          catch (error) { toast(error.message, 'warning'); return; }
          var newRow = [start, position];
          nextRows.push(newRow);
          draft.pendingStart = null;
          writeCutRows(draft, nextRows, newRow);
        }
        refreshCutDraft();
      }

      function deleteEndpoint(endpoint) {
        if (running || selected.size !== 1) return;
        var draft = currentCutDraft();
        if (draft.selected === -2 && draft.pendingStart !== null) {
          if (endpoint !== 'start') return;
          draft.pendingStart = null;
          draft.selected = -1;
        } else if (draft.selectedDraft >= 0) {
          var partial = draft.drafts[draft.selectedDraft];
          if (!partial || partial[endpoint] === null) return;
          partial[endpoint] = null;
          if (partial.start === null && partial.end === null) {
            draft.drafts.splice(draft.selectedDraft, 1);
            draft.selectedDraft = -1;
          }
        } else {
          var rows = currentCutRows();
          if (!rows[draft.selected]) return;
          var row = rows.splice(draft.selected, 1)[0];
          var fragment = { start: row[0], end: row[1] };
          fragment[endpoint] = null;
          draft.drafts.push(fragment);
          draft.selectedDraft = draft.drafts.length - 1;
          draft.selected = -1;
          writeCutRows(draft, rows, null);
        }
        refreshCutDraft();
      }

      function clearCutMarks() {
        if (running || selected.size !== 1) return;
        var draft = currentCutDraft();
        draft.text = '';
        draft.pendingStart = null;
        draft.selected = -1;
        draft.drafts = [];
        draft.selectedDraft = -1;
        refreshCutDraft();
      }

      function cutMarksComplete() {
        var draft = currentCutDraft();
        if (draft.pendingStart !== null || draft.drafts.length) {
          toast('还有未补齐的标记，请先补齐起点和终点，或删除该标记', 'warning');
          return false;
        }
        return true;
      }

      function deleteAt(endpoint, index, draftIndex) {
        var draft = currentCutDraft();
        if (draftIndex >= 0) {
          draft.selectedDraft = draftIndex;
          draft.selected = -1;
        } else {
          draft.selected = index;
          draft.selectedDraft = -1;
        }
        deleteEndpoint(endpoint);
      }

      function removeCutItem() {
        if (running || selected.size !== 1) return;
        var draft = currentCutDraft();
        if (draft.selected === -2 && draft.pendingStart !== null) {
          draft.pendingStart = null;
          draft.selected = -1;
        } else if (draft.selectedDraft >= 0) {
          if (!draft.drafts[draft.selectedDraft]) return;
          draft.drafts.splice(draft.selectedDraft, 1);
          draft.selectedDraft = -1;
        } else {
          var rows = currentCutRows();
          if (!rows[draft.selected]) return;
          rows.splice(draft.selected, 1);
          writeCutRows(draft, rows, null);
        }
        refreshCutDraft();
      }

      function showPointMenu(event, entries) {
        pointMenu.hidden = true;
        if (pointMenu._dismissEvents) pointMenu._dismissEvents.abort();
        if (running || selected.size !== 1 || !entries.length) return;
        var draft = currentCutDraft();
        var dismissEvents = new AbortController();
        pointMenu._dismissEvents = dismissEvents;
        function dismiss() {
          pointMenu.hidden = true;
          dismissEvents.abort();
          if (pointMenu._dismissEvents === dismissEvents) pointMenu._dismissEvents = null;
        }
        pointMenu.replaceChildren();
        entries.forEach(function (entry) {
          pointMenu.appendChild(h('button', {
            class: 'btn mini', type: 'button', role: 'menuitem',
            onclick: function () {
              dismiss();
              if (!running && selected.size === 1 && currentCutDraft() === draft) entry.run();
            }
          }, entry.label));
        });
        pointMenu.style.position = 'fixed';
        pointMenu.style.left = '8px';
        pointMenu.style.top = '8px';
        pointMenu.hidden = false;
        var rect = pointMenu.getBoundingClientRect();
        pointMenu.style.left = Math.max(8, Math.min(event.clientX, window.innerWidth - rect.width - 8)) + 'px';
        pointMenu.style.top = Math.max(8, Math.min(event.clientY, window.innerHeight - rect.height - 8)) + 'px';
        pointMenu.firstChild.focus({ preventScroll: true });
        window.requestAnimationFrame(function () {
          if (!dismissEvents.signal.aborted) {
            window.addEventListener('scroll', dismiss, { capture: true, signal: dismissEvents.signal });
          }
        });
        window.addEventListener('resize', dismiss, { signal: dismissEvents.signal });
        document.addEventListener('pointerdown', function (outsideEvent) {
          if (!pointMenu.contains(outsideEvent.target)) dismiss();
        }, { capture: true, signal: dismissEvents.signal });
        document.addEventListener('keydown', function (keyEvent) {
          if (keyEvent.key === 'Escape') dismiss();
        }, { signal: dismissEvents.signal });
      }

      function openCutItemMenu(event, index, draftIndex) {
        event.preventDefault();
        if (running || selected.size !== 1) return;
        var draft = currentCutDraft();
        var row = currentCutRows()[index];
        var partial = draft.drafts[draftIndex];
        var pending = index === -2 && draft.pendingStart !== null;
        if (!row && !partial && !pending) return;
        draft.selected = index;
        draft.selectedDraft = draftIndex;
        refreshCutDraft();
        var entries = [];
        if (row || pending || (partial && partial.start !== null)) entries.push({
          label: '删除起点', run: function () { deleteEndpoint('start'); }
        });
        if (row || (partial && partial.end !== null)) entries.push({
          label: '删除终点', run: function () { deleteEndpoint('end'); }
        });
        entries.push({ label: row ? '删除片段' : '删除标记', run: removeCutItem });
        showPointMenu(event, entries);
      }

      function openPointMenu(event) {
        event.preventDefault();
        if (running || selected.size !== 1 || previewDurationMs <= 0) return;
        var draft = currentCutDraft();
        var rect = timeTrack.getBoundingClientRect();
        var ratio = Math.min(1, Math.max(0,
          (event.clientX - rect.left - 6) / Math.max(1, rect.width - 12)));
        var at = ratio * previewDurationMs;
        var tolerance = Math.max(350, Math.min(1500, previewDurationMs * 0.005));
        var entries = [];
        currentCutRows().forEach(function (row, index) {
          ['start', 'end'].forEach(function (endpoint, endIndex) {
            var value = row[endIndex];
            if (Math.abs(value - at) <= tolerance) entries.push({
              label: '片段 ' + (index + 1) + ' · 删除' + (endpoint === 'start' ? '起点' : '终点') + ' · ' + videoClock(value),
              endpoint: endpoint, index: index, draftIndex: -1, value: value
            });
          });
        });
        draft.drafts.forEach(function (item, index) {
          ['start', 'end'].forEach(function (endpoint) {
            var value = item[endpoint];
            if (value !== null && Math.abs(value - at) <= tolerance) entries.push({
              label: '待补 ' + (index + 1) + ' · 删除' + (endpoint === 'start' ? '起点' : '终点') + ' · ' + videoClock(value),
              endpoint: endpoint, index: -1, draftIndex: index, value: value
            });
          });
        });
        if (draft.pendingStart !== null && Math.abs(draft.pendingStart - at) <= tolerance) {
          entries.push({ label: '待标起点 · 删除起点 · ' + videoClock(draft.pendingStart),
            endpoint: 'start', index: -2, draftIndex: -1 });
        }
        showPointMenu(event, entries.map(function (entry) {
          return { label: entry.label, run: function () {
            deleteAt(entry.endpoint, entry.index, entry.draftIndex);
          } };
        }));
      }

      timeTrack.addEventListener('contextmenu', openPointMenu);
      previewHost.addEventListener('click', function (event) {
        if (!pointMenu.contains(event.target) && event.target !== rangeLayer) pointMenu.hidden = true;
      });
      host.addEventListener('pointerdown', function (event) {
        if (!pointMenu.contains(event.target)) pointMenu.hidden = true;
      });
      host.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') pointMenu.hidden = true;
      });
      host.addEventListener('scroll', function () { pointMenu.hidden = true; }, true);

      seek.addEventListener('input', function () {
        previewVideo.currentTime = Number(seek.value) / 1000;
        refreshMarkers();
      });
      previewVideo.addEventListener('timeupdate', function () {
        seek.value = Math.round((previewVideo.currentTime || 0) * 1000);
        refreshMarkers();
      });
      function updatePreviewDuration() {
        var duration = Number(previewVideo.duration);
        previewDurationMs = selected.size === 1 && isFinite(duration) && duration > 0
          ? Math.round(duration * 1000) : 0;
        seek.max = previewDurationMs;
        refreshMarkers();
      }
      previewVideo.addEventListener('loadedmetadata', updatePreviewDuration);
      previewVideo.addEventListener('durationchange', updatePreviewDuration);
      markStartBtn.addEventListener('click', function () {
        markEndpoint('start');
      });
      markEndBtn.addEventListener('click', function () {
        markEndpoint('end');
      });
      removeSegmentBtn.addEventListener('click', removeCutItem);
      deleteStartBtn.addEventListener('click', function () { deleteEndpoint('start'); });
      deleteEndBtn.addEventListener('click', function () { deleteEndpoint('end'); });
      clearSegmentsBtn.addEventListener('click', function () {
        clearCutMarks();
      });
      previewHost.addEventListener('keydown', function (event) {
        if (event.ctrlKey || event.altKey || event.metaKey || event.repeat
            || event.target.closest('textarea,select,input:not([type=range]),[contenteditable=true]')) return;
        var key = event.key.toLowerCase();
        var button = key === 'i' ? markStartBtn : (key === 'o' ? markEndBtn : null);
        if (!button || button.disabled) return;
        event.preventDefault();
        button.click();
      });
      var columns = [
        { key: 'name', label: '文件名' },
        { key: 'dir', label: '目录' },
        { key: 'size', label: '大小' },
        { key: 'mtime', label: '修改时间' }
      ];

      var tabs = h('div', { class: 'tabs' });
      var tabHost = h('div');
      [['convert', '转换'], ['merge', '合并'], ['cut', '切割'],
       ['compress', '压缩'], ['tracks', '轨道'], ['snapshot', '截图'],
       ['metadata', '元数据']].forEach(function (pair) {
        tabs.appendChild(h('button', {
          class: 'tab' + (state.video.tab === pair[0] ? ' active' : ''),
          type: 'button', dataset: { tab: pair[0] },
          onclick: function () {
            state.video.tab = pair[0];
            tabs.querySelectorAll('.tab').forEach(function (button) {
              button.classList.toggle('active', button.dataset.tab === pair[0]);
            });
            renderTab();
          }
        }, pair[1]));
      });
      opHost.appendChild(tabs);
      opHost.appendChild(tabHost);

      selectAll.addEventListener('change', function () {
        selected.clear();
        if (selectAll.checked) {
          sources.items.forEach(function (item) { selected.add(item.path); });
        }
        draw();
      });
      rescan.addEventListener('click', function () {
        selected.clear();
        renderVideo(host);
      });

      function updateButtons() {
        pointMenu.hidden = true;
        selectedLabel.textContent = '已选 ' + selected.size + ' 个';
        selectAll.checked = sources.items.length > 0
          && selected.size === sources.items.length;
        selectAll.indeterminate = selected.size > 0
          && selected.size < sources.items.length;
        syncPreview();
        refreshMarkers();
        actionRefreshers.forEach(function (refresh) { refresh(); });
      }

      var previewPath = '';

      function syncPreview() {
        var paths = selectedPaths();
        if (paths.length !== 1) {
          previewHost.style.display = 'none';
          if (previewPath) {
            previewPath = '';
            previewVideo.removeAttribute('src');
            previewVideo.load();
          }
          previewDurationMs = 0;
          seek.max = '0';
          seek.value = '0';
          return;
        }
        previewHost.style.display = '';
        if (paths[0] === previewPath) return;
        previewPath = paths[0];
        previewDurationMs = 0;
        seek.max = '0';
        seek.value = '0';
        previewNote.textContent = '勾选 1 个视频即可预览（拖动进度按需加载）。'
          + 'MKV / AVI 等浏览器不支持的格式可能无法播放，请用桌面端。';
        previewVideo.src = withToken('/api/tools/video/stream?path='
          + encodeURIComponent(paths[0]));
        previewVideo.load();
      }

      function draw() {
        var rows = sortRows(sources.items, columns, state.video);
        var head = h('tr', null, h('th', { style: 'width:36px' }, ''));
        columns.forEach(function (column) {
          var mark = state.video.order === column.key
            ? (state.video.asc ? ' ↑' : ' ↓') : '';
          head.appendChild(h('th', {
            class: 'sortable',
            onclick: function () {
              cycleSort(state.video, column.key);
              draw();
            }
          }, column.label + mark));
        });
        var body = h('tbody');
        rows.forEach(function (item) {
          var check = h('input', {
            type: 'checkbox', checked: selected.has(item.path)
          });
          check.addEventListener('change', function () {
            if (check.checked) selected.add(item.path);
            else selected.delete(item.path);
            updateButtons();
          });
          body.appendChild(h('tr', null,
            h('td', null, check),
            h('td', null, item.name || '-'),
            h('td', { class: 'muted small' }, item.dir || '-'),
            h('td', { class: 'num' }, fmtBytes(item.size)),
            h('td', null, item.mtime || '-')));
        });
        listHost.replaceChildren(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, head), body)));
        updateButtons();
      }

      function selectedPaths() {
        return sortRows(sources.items, columns, state.video)
          .filter(function (item) { return selected.has(item.path); })
          .map(function (item) { return item.path; });
      }

      function makeSelect(items, selectedValue) {
        return h('select', { class: 'select' }, items.map(function (item) {
          return h('option', {
            value: item.value,
            selected: item.value === selectedValue
          }, item.label);
        }));
      }

      function runOp(url, body, label) {
        if (running) return;
        running = true;
        updateButtons();
        post(url, body).then(function (data) {
          watchJob(jobHost, data.job, function (job) {
            running = false;
            updateButtons();
            var summary = job.result && job.result.summary
              ? job.result.summary : '已完成';
            toast(summary, 'success');
            showOpResult(job);
            draw();
          }, {
            cancelable: true,
            onSettled: function (job) {
              running = false;
              updateButtons();
              if (job.status === 'cancelled') {
                toast(label + '已取消', 'info');
              }
            }
          });
        }).catch(function (error) {
          running = false;
          updateButtons();
          toast(label + '失败：' + error.message, 'error');
        });
      }

      function renderConvertPanel() {
        var convertOptions = overview.convert_options || {};
        var extension = makeSelect(
          overview.convert_extensions || [
            { value: '.mp4', label: 'MP4' },
            { value: '.mkv', label: 'MKV' },
            { value: '.mov', label: 'MOV' }
          ], overview.output_extension || '.mp4');
        var preserveMetadata = h('input', {
          type: 'checkbox', checked: convertOptions.preserve_metadata !== false
        });
        var preserveTimestamps = h('input', {
          type: 'checkbox', checked: convertOptions.preserve_timestamps !== false
        });
        var enableCache = h('input', {
          type: 'checkbox', checked: convertOptions.enable_cache !== false
        });
        var encodeFallback = h('input', {
          type: 'checkbox', checked: convertOptions.enable_encode_fallback === true
        });
        var btn = h('button', { class: 'btn primary', type: 'button' }, '转换选中视频');
        var clearCacheBtn = h('button', { class: 'btn', type: 'button' }, '清除转换缓存');
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' },
            '转换参数只作用于本次任务；输出到源视频同目录，源视频始终保留。'),
          h('span', { style: 'flex:1' }), clearCacheBtn, btn));
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '输出格式'), extension,
          h('label', { class: 'check small' }, preserveMetadata, ' 保留元数据'),
          h('label', { class: 'check small' }, preserveTimestamps, ' 保留时间戳')));
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('label', { class: 'check small' }, enableCache, ' 启用转换缓存'),
          h('label', { class: 'check small' }, encodeFallback, ' 无损失败时转码'),
          h('span', { class: 'muted small' }, '缓存只记录源文件状态，不删除视频。')));
        var sync = function () {
          btn.disabled = running || selected.size === 0;
          clearCacheBtn.disabled = running;
          extension.disabled = running;
          preserveMetadata.disabled = running;
          preserveTimestamps.disabled = running;
          enableCache.disabled = running;
          encodeFallback.disabled = running;
          btn.textContent = running ? '处理中…' : '转换选中视频';
        };
        actionRefreshers.push(sync);
        sync();
        btn.addEventListener('click', function () {
          var paths = selectedPaths();
          if (!paths.length) return;
          runOp('/api/tools/video/convert', {
            paths: paths,
            output_extension: extension.value,
            preserve_metadata: preserveMetadata.checked,
            preserve_timestamps: preserveTimestamps.checked,
            enable_cache: enableCache.checked,
            enable_encode_fallback: encodeFallback.checked
          }, '转换');
        });
        clearCacheBtn.addEventListener('click', function () {
          if (running || !window.confirm(
            '清除转换缓存记录？\n\n只删除转换记录，不删除视频文件。')) return;
          clearCacheBtn.disabled = true;
          post('/api/tools/video/convert-cache/clear', { confirmed: true }).then(function (data) {
            toast(data.summary || '转换缓存已清除', 'success');
          }).catch(function (error) {
            toast('清除转换缓存失败：' + error.message + '，请重试', 'error');
          }).then(function () {
            sync();
          });
        });
        var rotationSel = makeSelect([
          { value: '0', label: '0°' }, { value: '90', label: '90°' },
          { value: '180', label: '180°' }, { value: '270', label: '270°' }
        ], '0');
        rotationSel.setAttribute('aria-label', '旋转角度');
        var rotateBtn = h('button', { class: 'btn primary', type: 'button' }, '导出旋转');
        tabHost.appendChild(h('div', { class: 'toolbar video-rotation-row' },
          h('span', { class: 'muted small' }, '旋转'), rotationSel,
          h('span', { class: 'grow' }), rotateBtn));
        tabHost.appendChild(h('div', { class: 'muted small' },
          '旋转单独导出新文件（不转码），保留原标签；MKV 旋转信息部分播放器可能忽略。'));
        var syncRotation = function () {
          rotateBtn.disabled = running || selected.size !== 1;
          rotationSel.disabled = running || selected.size !== 1;
        };
        actionRefreshers.push(syncRotation);
        syncRotation();
        rotateBtn.addEventListener('click', function () {
          var paths = selectedPaths();
          if (paths.length !== 1 || running) return;
          var path = paths[0];
          var rotation = Number(rotationSel.value);
          running = true;
          updateButtons();
          api('/api/tools/video/metadata?path=' + encodeURIComponent(path))
            .then(function (data) {
              running = false;
              runOp('/api/tools/video/metadata/write', {
                path: path, tags: data.tags || {}, rotation: rotation
              }, '旋转');
            }).catch(function (error) {
              running = false;
              updateButtons();
              toast('读取原标签失败：' + error.message + '，请重试', 'error');
            });
        });
      }

      function renderCompressPanel() {
        var preset = makeSelect(overview.compress_presets || [], 'normal');
        var resolution = makeSelect(overview.resolutions || [], 'keep');
        var clean = h('input', { type: 'checkbox', checked: true });
        var btn = h('button', { class: 'btn primary', type: 'button' }, '压缩选中视频');
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '压缩强度'), preset,
          h('span', { class: 'muted small' }, '分辨率'), resolution,
          h('label', { class: 'check small' }, clean, ' 清除元数据'),
          h('span', { style: 'flex:1' }), btn));
        tabHost.appendChild(h('div', { class: 'muted small' },
          '输出到源视频同目录（<文件名>_compressed_video），源文件不动，同名自动加序号；大文件耗时较长。'));
        var sync = function () {
          btn.disabled = running || selected.size === 0;
          btn.textContent = running ? '处理中…' : '压缩选中视频';
        };
        actionRefreshers.push(sync);
        sync();
        btn.addEventListener('click', function () {
          var paths = selectedPaths();
          if (!paths.length) return;
          runOp('/api/tools/video/compress', {
            paths: paths,
            preset: preset.value,
            resolution: resolution.value,
            clear_metadata: clean.checked
          }, '压缩');
        });
      }

      function renderMergePanel() {
        var mode = makeSelect(overview.merge_modes || [], 'copy');
        var ext = makeSelect((overview.merge_exts || ['.mp4']).map(function (value) {
          return { value: value, label: value };
        }), '.mp4');
        var name = h('input', {
          class: 'input grow', placeholder: '合并文件名，留空自动命名',
          'aria-label': '合并文件名', title: '合并文件名，留空自动命名 合并_日期_时间'
        });
        var btn = h('button', { class: 'btn primary', type: 'button' }, '合并选中视频');
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '方式'), mode,
          h('span', { class: 'muted small' }, '格式'), ext,
          name,
          h('span', { style: 'flex:1' }), btn));
        tabHost.appendChild(h('div', { class: 'muted small' },
          '勾选 2 个以上视频，按上方表格当前排序顺序合并（可点表头调整顺序）；输出到工作目录根，不覆盖已有文件。'));
        var sync = function () {
          btn.disabled = running || selected.size < 2;
          btn.textContent = running ? '处理中…' : '合并选中视频';
        };
        actionRefreshers.push(sync);
        sync();
        btn.addEventListener('click', function () {
          var paths = selectedPaths();
          if (paths.length < 2) {
            toast('至少选择 2 个视频才能合并', 'warning');
            return;
          }
          runOp('/api/tools/video/merge', {
            paths: paths,
            mode: mode.value,
            output_name: name.value.trim(),
            output_ext: ext.value
          }, '合并');
        });
      }

      function parseTimeMs(value) {
        var parts = String(value || '').trim().split(':');
        var seconds = null;
        if (parts.length === 1) {
          seconds = Number(parts[0]);
        } else if (parts.length === 2) {
          seconds = Number(parts[0]) * 60 + Number(parts[1]);
        } else if (parts.length === 3) {
          seconds = Number(parts[0]) * 3600 + Number(parts[1]) * 60 + Number(parts[2]);
        }
        if (seconds == null || !isFinite(seconds) || seconds < 0) return null;
        return Math.round(seconds * 1000);
      }

      function parseSegments(text) {
        var rows = [];
        String(text || '').split(/\n+/).forEach(function (line) {
          var trimmed = line.trim();
          if (!trimmed) return;
          var parts = trimmed.split('-');
          if (parts.length !== 2) {
            throw new Error('片段格式不正确：' + trimmed);
          }
          var start = parseTimeMs(parts[0]);
          var end = parseTimeMs(parts[1]);
          if (start == null || end == null) {
            throw new Error('时间格式不正确：' + trimmed);
          }
          if (end <= start) {
            throw new Error('结束时间必须大于开始时间：' + trimmed);
          }
          rows.push([start, end]);
        });
        if (!rows.length) throw new Error('请至少填写一个片段');
        return rows;
      }

      function renderCutPanel() {
        var exportSel = makeSelect(overview.cut_exports || [], 'each');
        var modeSel = makeSelect(overview.cut_modes || [], 'copy');
        var nameInput = h('input', {
          class: 'input grow', placeholder: '合并文件名，留空自动命名',
          'aria-label': '切割合并文件名', title: '切割合并文件名，留空自动命名'
        });
        var nameRow = h('div', { class: 'toolbar', style: 'display:none' },
          nameInput);
        var segments = h('textarea', {
          class: 'textarea', rows: '4', value: currentCutDraft().text,
          'aria-label': '切割片段',
          placeholder: '每行一个片段：开始-结束，例如\n00:10-01:20\n01:45-02:30'
        });
        var segmentList = h('div', { class: 'video-segment-list' });
        var segmentError = h('div', { class: 'video-segment-error small', role: 'status' });
        var btn = h('button', { class: 'btn primary', type: 'button' }, '切割选中视频');
        var chapterBtn = h('button', { class: 'btn', type: 'button' }, '写入章节');
        var detectKind = makeSelect([
          { value: 'silence', label: '静音' },
          { value: 'black', label: '黑帧' },
          { value: 'scene', label: '场景切换' }
        ], 'silence');
        var detThreshold = h('input', {
          class: 'input', style: 'width:92px', value: '-30'
        });
        var detUnit = h('span', { class: 'muted small' }, 'dB');
        var detMin = h('input', {
          class: 'input', style: 'width:72px', value: '0.5'
        });
        var detBtn = h('button', { class: 'btn', type: 'button' }, '检测');
        var fillBtn = h('button', {
          class: 'btn', type: 'button', disabled: true
        }, '填入片段');
        var clearBtn = h('button', {
          class: 'btn ghost', type: 'button', disabled: true
        }, '清空切点');
        var expCsvBtn = h('button', { class: 'btn', type: 'button' }, '导出 CSV');
        var expEdlBtn = h('button', { class: 'btn', type: 'button' }, '导出 EDL');
        var expChapBtn = h('button', { class: 'btn', type: 'button' }, '导出章节文件');
        var impCsvBtn = h('button', { class: 'btn', type: 'button' }, '导入 CSV');
        var csvInput = h('input', {
          type: 'file', accept: '.csv,text/csv', style: 'display:none'
        });
        var detInfo = h('div', { class: 'muted small', style: 'margin:6px 0' },
          '选择 1 个视频后检测；结果可一键填入下方片段。');
        var detectPoints = [];
        var detectDuration = 0;
        var detectPath = '';
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '导出'), exportSel,
          h('span', { class: 'muted small' }, '方式'), modeSel,
          h('span', { style: 'flex:1' }), chapterBtn, btn));
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '自动检测'), detectKind,
          h('span', { class: 'muted small' }, '阈值'),
          detThreshold, detUnit,
          h('span', { class: 'muted small' }, '最短'), detMin,
          h('span', { class: 'muted small' }, '秒'), detBtn,
          fillBtn, clearBtn));
        tabHost.appendChild(detInfo);
        tabHost.appendChild(segmentList);
        tabHost.appendChild(segments);
        tabHost.appendChild(segmentError);
        tabHost.appendChild(h('div', { class: 'toolbar', style: 'margin-top:8px' },
          h('span', { class: 'muted small' }, '片段清单'),
          expCsvBtn, expEdlBtn, expChapBtn, impCsvBtn, csvInput));
        tabHost.appendChild(nameRow);
        tabHost.appendChild(h('div', { class: 'muted small', style: 'margin-top:8px' },
          '先在表格勾选 1 个视频；时间可用秒（90）或时间码（01:30 / 00:01:30）。输出到工作目录根，不覆盖已有文件。'
          + '检测只读视频不生成文件：静音阈值用 dB（-60 到 0），黑帧与场景用 0.01 到 1；'
          + '「写入章节」会把上方片段写成章节并封装为新视频（不转码）。'
          + '片段清单导出可交给剪辑软件（EDL / 章节），导入 CSV 会覆盖上方片段。'));
        var detectDefaults = {
          silence: { value: '-30', unit: 'dB' },
          black: { value: '0.10', unit: '' },
          scene: { value: '0.40', unit: '' }
        };
        detectKind.addEventListener('change', function () {
          var preset = detectDefaults[detectKind.value];
          detThreshold.value = preset.value;
          detUnit.textContent = preset.unit;
          detMin.disabled = detectKind.value === 'scene';
        });
        detMin.disabled = detectKind.value === 'scene';

        function msClock(ms) {
          return videoClock(ms);
        }

        function refreshCutEditor() {
          var draft = currentCutDraft();
          if (segments.value !== draft.text) segments.value = draft.text;
          segments.disabled = running || selected.size !== 1;
          segmentList.replaceChildren();
          segmentError.textContent = '';
          var rows = [];
          if (draft.text.trim()) {
            try { rows = parseSegments(draft.text); }
            catch (error) { segmentError.textContent = error.message; }
          }
          rows.forEach(function (row, index) {
            var select = h('button', {
              class: 'btn mini video-segment' + (index === draft.selected ? ' active' : ''),
              type: 'button', disabled: running,
              'aria-pressed': index === draft.selected ? 'true' : 'false',
              title: '单击选中片段，双击定位到开始，右键删除片段或端点'
            }, String(index + 1) + '. ' + videoClock(row[0]) + '–' + videoClock(row[1]));
            select.addEventListener('click', function () {
              draft.selected = index;
              draft.selectedDraft = -1;
              segmentList.querySelectorAll('.video-segment, .video-segment-draft').forEach(function (button) {
                button.classList.toggle('active', button === select);
                button.setAttribute('aria-pressed', button === select ? 'true' : 'false');
              });
              refreshMarkers();
            });
            select.addEventListener('dblclick', function () {
              seek.value = row[0];
              previewVideo.currentTime = row[0] / 1000;
              refreshMarkers();
            });
            select.addEventListener('contextmenu', function (event) {
              openCutItemMenu(event, index, -1);
            });
            segmentList.appendChild(select);
          });
          draft.drafts.forEach(function (item, index) {
            var missing = item.start === null ? '起点' : '终点';
            var fixed = item.start === null ? item.end : item.start;
            var select = h('button', {
              class: 'btn mini video-segment-draft'
                + (index === draft.selectedDraft ? ' active' : ''),
              type: 'button', disabled: running,
              'aria-pressed': index === draft.selectedDraft ? 'true' : 'false',
              title: '选择后移动指针并标记缺少的端点'
            }, '待补 ' + (index + 1) + ' · 缺少' + missing
              + (fixed === null ? '' : ' · ' + videoClock(fixed)));
            select.addEventListener('click', function () {
              draft.selected = -1;
              draft.selectedDraft = index;
              segmentList.querySelectorAll('.video-segment, .video-segment-draft')
                .forEach(function (button) {
                  button.classList.toggle('active', button === select);
                  button.setAttribute('aria-pressed', button.classList.contains('active') ? 'true' : 'false');
                });
              refreshMarkers();
            });
            select.addEventListener('dblclick', function () {
              if (fixed === null) return;
              seek.value = fixed;
              previewVideo.currentTime = fixed / 1000;
              refreshMarkers();
            });
            select.addEventListener('contextmenu', function (event) {
              openCutItemMenu(event, -1, index);
            });
            segmentList.appendChild(select);
          });
          if (draft.pendingStart !== null) {
            var pending = h('button', {
              class: 'btn mini video-segment-draft video-segment-pending'
                + (draft.selected === -2 ? ' active' : ''),
              type: 'button', disabled: running,
              'aria-pressed': draft.selected === -2 ? 'true' : 'false',
              title: '选择后标记终点，右键可删除该起点'
            }, '待标终点 · 起点 ' + videoClock(draft.pendingStart));
            pending.addEventListener('click', function () {
              draft.selected = -2;
              draft.selectedDraft = -1;
              segmentList.querySelectorAll('.video-segment, .video-segment-draft')
                .forEach(function (button) {
                  button.classList.toggle('active', button === pending);
                  button.setAttribute('aria-pressed', button === pending ? 'true' : 'false');
                });
              refreshMarkers();
            });
            pending.addEventListener('dblclick', function () {
              seek.value = draft.pendingStart;
              previewVideo.currentTime = draft.pendingStart / 1000;
              refreshMarkers();
            });
            pending.addEventListener('contextmenu', function (event) {
              openCutItemMenu(event, -2, -1);
            });
            segmentList.appendChild(pending);
          }
        }
        cutEditorRefresh = refreshCutEditor;
        segments.addEventListener('input', function () {
          var draft = currentCutDraft();
          draft.text = segments.value;
          draft.selected = -1;
          draft.selectedDraft = -1;
          refreshCutDraft();
        });

        function resetDetect() {
          detectPoints = [];
          detectDuration = 0;
          detectPath = '';
          fillBtn.disabled = true;
          clearBtn.disabled = true;
        }
        exportSel.addEventListener('change', function () {
          nameRow.style.display = exportSel.value === 'each' ? 'none' : '';
        });
        var sync = function () {
          var disabled = running || selected.size !== 1;
          btn.disabled = disabled;
          chapterBtn.disabled = disabled;
          detBtn.disabled = disabled;
          expCsvBtn.disabled = running;
          expEdlBtn.disabled = running;
          expChapBtn.disabled = running;
          impCsvBtn.disabled = running;
          fillBtn.disabled = running || !detectPoints.length || !detectDuration;
          clearBtn.disabled = running || !detectPoints.length;
          btn.textContent = running ? '处理中…' : '切割选中视频';
          chapterBtn.textContent = running ? '处理中…' : '写入章节';
          detBtn.textContent = running ? '处理中…' : '检测';
          refreshCutEditor();
        };
        actionRefreshers.push(sync);
        sync();
        detBtn.addEventListener('click', function () {
          var paths = selectedPaths();
          if (paths.length !== 1) {
            toast('请先在表格勾选 1 个视频', 'warning');
            return;
          }
          var threshold = Number(detThreshold.value);
          if (!isFinite(threshold)) {
            toast('请填写检测阈值', 'warning');
            return;
          }
          if (detectKind.value === 'silence') {
            if (threshold < -60 || threshold > 0) {
              toast('静音阈值需在 -60 到 0 dB 之间', 'warning');
              return;
            }
          } else if (threshold < 0.01 || threshold > 1) {
            toast('阈值需在 0.01 到 1 之间', 'warning');
            return;
          }
          var minSec = detectKind.value === 'scene' ? 0.5 : Number(detMin.value);
          if (detectKind.value !== 'scene'
              && (!isFinite(minSec) || minSec < 0.1 || minSec > 10)) {
            toast('最短时长需在 0.1 到 10 秒之间', 'warning');
            return;
          }
          running = true;
          updateButtons();
          post('/api/tools/video/detect', {
            path: paths[0], kind: detectKind.value,
            threshold: threshold, min_sec: minSec
          }).then(function (data) {
            watchJob(jobHost, data.job, function (job) {
              running = false;
              updateButtons();
              var result = job.result || {};
              detectPoints = (result.points || []).slice();
              detectDuration = Number(result.duration_ms || 0);
              detectPath = String(result.path || '');
              var found = result.summary || '检测完成';
              detInfo.textContent = found
                + (detectDuration ? ' · 时长 ' + msClock(detectDuration) : '')
                + (detectPoints.length ? '，可点「填入片段」' : '，没有可用切点');
              toast(found, 'success');
            }, {
              cancelable: true,
              onSettled: function (job) {
                running = false;
                updateButtons();
                if (job.status === 'cancelled') {
                  detInfo.textContent = '检测已取消。';
                  toast('检测已取消', 'info');
                }
              }
            });
          }).catch(function (error) {
            running = false;
            updateButtons();
            toast('检测失败：' + error.message, 'error');
          });
        });
        fillBtn.addEventListener('click', function () {
          if (!detectPoints.length || !detectDuration) {
            toast('请先执行检测', 'warning');
            return;
          }
          var paths = selectedPaths();
          if (paths.length !== 1 || (detectPath && paths[0] !== detectPath)) {
            toast('当前选中的视频已变化，请重新检测', 'warning');
            return;
          }
          var bounds = [0];
          detectPoints.forEach(function (point) {
            if (point > 0 && point < detectDuration) bounds.push(point);
          });
          bounds.push(detectDuration);
          var rows = [];
          for (var index = 1; index < bounds.length; index += 1) {
            if (bounds[index] - bounds[index - 1] >= 400) {
              rows.push(msClock(bounds[index - 1]) + '-'
                + msClock(bounds[index]));
            }
          }
          if (!rows.length) {
            toast('切点间隔太短，未生成片段', 'warning');
            return;
          }
          var draft = currentCutDraft();
          draft.text = rows.join('\n');
          draft.pendingStart = null;
          draft.selected = rows.length ? 0 : -1;
          draft.drafts = [];
          draft.selectedDraft = -1;
          refreshCutDraft();
          toast('已按切点填入 ' + rows.length + ' 个片段', 'success');
        });
        clearBtn.addEventListener('click', function () {
          resetDetect();
          detInfo.textContent = '已清空切点。';
        });

        function segmentDocName() {
          var paths = selectedPaths();
          if (paths.length !== 1) return '';
          var name = String(paths[0]).split('/').pop();
          return name.replace(/\.[^.]+$/, '');
        }

        function exportSegmentsDoc(fmt, label) {
          if (!cutMarksComplete()) return;
          var parsed;
          try {
            parsed = parseSegments(segments.value);
          } catch (error) {
            toast(error.message, 'warning');
            return;
          }
          expCsvBtn.disabled = true;
          expEdlBtn.disabled = true;
          expChapBtn.disabled = true;
          var stem = segmentDocName();
          downloadPost('/api/tools/video/segments/export', {
            segments: parsed, format: fmt, name: stem ? stem + '_片段' : '片段清单'
          }, (stem || '片段') + '.' + (fmt === 'chapters' ? 'txt' : fmt)).then(function () {
            toast('已导出 ' + label + '：' + parsed.length + ' 个片段', 'success');
          }).catch(function (error) {
            toast(error.message, 'error');
          }).then(function () {
            sync();
          });
        }

        expCsvBtn.addEventListener('click', function () {
          exportSegmentsDoc('csv', 'CSV');
        });
        expEdlBtn.addEventListener('click', function () {
          exportSegmentsDoc('edl', 'EDL');
        });
        expChapBtn.addEventListener('click', function () {
          exportSegmentsDoc('chapters', '章节文件');
        });
        impCsvBtn.addEventListener('click', function () {
          csvInput.value = '';
          csvInput.click();
        });
        csvInput.addEventListener('change', function () {
          var file = csvInput.files && csvInput.files[0];
          if (!file) return;
          if (file.size > 1024 * 512) {
            toast('CSV 文件过大（上限 512KB）', 'warning');
            return;
          }
          file.text().then(function (text) {
            return post('/api/tools/video/segments/import', { csv: text });
          }).then(function (data) {
            var draft = currentCutDraft();
            draft.text = data.text || '';
            draft.pendingStart = null;
            draft.selected = data.count ? 0 : -1;
            draft.drafts = [];
            draft.selectedDraft = -1;
            refreshCutDraft();
            toast('已导入 ' + data.count + ' 个片段', 'success');
          }).catch(function (error) {
            toast('导入失败：' + error.message, 'error');
          });
        });
        chapterBtn.addEventListener('click', function () {
          var paths = selectedPaths();
          if (paths.length !== 1) {
            toast('请先在表格勾选 1 个视频', 'warning');
            return;
          }
          if (!cutMarksComplete()) return;
          var parsed;
          try {
            parsed = parseSegments(segments.value);
          } catch (error) {
            toast(error.message, 'warning');
            return;
          }
          runOp('/api/tools/video/chapters/write', {
            path: paths[0], segments: parsed
          }, '写入章节');
        });
        btn.addEventListener('click', function () {
          var paths = selectedPaths();
          if (paths.length !== 1) {
            toast('请先在表格勾选 1 个视频', 'warning');
            return;
          }
          if (!cutMarksComplete()) return;
          var parsed;
          try {
            parsed = parseSegments(segments.value);
          } catch (error) {
            toast(error.message, 'warning');
            return;
          }
          runOp('/api/tools/video/cut', {
            path: paths[0],
            segments: parsed,
            mode: modeSel.value,
            export: exportSel.value,
            merged_name: nameInput.value.trim()
          }, '切割');
        });
      }

      function renderSnapshotPanel() {
        var fmt = makeSelect(overview.snapshot_formats || [], 'jpg');
        var position = h('input', {
          class: 'input', placeholder: '时间点：90 或 01:30 或 00:01:30'
        });
        var singleBtn = h('button', { class: 'btn primary', type: 'button' }, '截取单帧');
        var interval = h('input', {
          class: 'input', placeholder: '间隔秒数，如 10'
        });
        var everyBtn = h('button', { class: 'btn', type: 'button' }, '按间隔抽帧');
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '格式'), fmt,
          position, singleBtn));
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '抽帧间隔'), interval, everyBtn));
        tabHost.appendChild(h('div', { class: 'muted small', style: 'margin-top:8px' },
          '先在表格勾选 1 个视频；单帧输出到视频同目录，按间隔抽帧输出到「<文件名>_frames」文件夹（JPG）。'));
        var sync = function () {
          var disabled = running || selected.size !== 1;
          singleBtn.disabled = disabled;
          everyBtn.disabled = disabled;
          singleBtn.textContent = running ? '处理中…' : '截取单帧';
          everyBtn.textContent = running ? '处理中…' : '按间隔抽帧';
        };
        actionRefreshers.push(sync);
        sync();
        singleBtn.addEventListener('click', function () {
          var paths = selectedPaths();
          if (paths.length !== 1) {
            toast('请先在表格勾选 1 个视频', 'warning');
            return;
          }
          if (!position.value.trim()) {
            toast('请填写截图时间点', 'warning');
            return;
          }
          runOp('/api/tools/video/snapshot', {
            path: paths[0], mode: 'single',
            position: position.value.trim(), format: fmt.value
          }, '截图');
        });
        everyBtn.addEventListener('click', function () {
          var paths = selectedPaths();
          if (paths.length !== 1) {
            toast('请先在表格勾选 1 个视频', 'warning');
            return;
          }
          var seconds = Number(interval.value);
          if (!isFinite(seconds) || seconds < 0.1) {
            toast('抽帧间隔至少 0.1 秒', 'warning');
            return;
          }
          runOp('/api/tools/video/snapshot', {
            path: paths[0], mode: 'interval', interval_sec: seconds,
            format: 'jpg'
          }, '抽帧');
        });
      }

      function renderTracksPanel() {
        var infoHost = h('div');
        var tableHost = h('div');
        var trackBoxes = [];
        var reloadBtn = h('button', { class: 'btn', type: 'button' }, '刷新轨道');
        var extractBtn = h('button', { class: 'btn primary', type: 'button' }, '提取全部轨道');
        var extractSelectedBtn = h('button', { class: 'btn', type: 'button' }, '提取选中轨道');
        var removeBtn = h('button', { class: 'btn danger', type: 'button' }, '删除选中轨道');
        var audioSel = h('select', { class: 'select grow' });
        var subSel = h('select', { class: 'select grow' });
        var audioAppendBtn = h('button', { class: 'btn', type: 'button' }, '追加音轨');
        var audioReplaceBtn = h('button', { class: 'btn', type: 'button' }, '替换音轨');
        var subtitleBtn = h('button', { class: 'btn', type: 'button' }, '添加字幕');
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '先在表格勾选 1 个视频；提取与删除都只生成新文件。'),
          h('span', { style: 'flex:1' }), reloadBtn, extractSelectedBtn, extractBtn));
        tabHost.appendChild(infoHost);
        tabHost.appendChild(tableHost);
        tabHost.appendChild(h('div', { class: 'toolbar', style: 'margin-top:8px' },
          h('span', { style: 'flex:1' }), removeBtn));
        tabHost.appendChild(h('div', { class: 'card', style: 'margin-top:12px' },
          h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '外部音轨 / 字幕'),
          h('div', { class: 'toolbar' },
            h('span', { class: 'muted small' }, '音轨文件'), audioSel,
            audioAppendBtn, audioReplaceBtn),
          h('div', { class: 'toolbar' },
            h('span', { class: 'muted small' }, '字幕文件'), subSel, subtitleBtn),
          h('div', { class: 'muted small' },
            '只列出工作目录内的文件；输出到工作目录根，源视频不变；'
            + '外部音轨编码不适合 mp4 时会自动改用 mkv。')));

        function currentPath() {
          var paths = selectedPaths();
          return paths.length === 1 ? paths[0] : '';
        }

        function sync() {
          var one = !!currentPath();
          reloadBtn.disabled = running || !one;
          extractBtn.disabled = running || !one;
          extractSelectedBtn.disabled = running || !one
            || !trackBoxes.some(function (entry) { return entry.box.checked; });
          removeBtn.disabled = running || !one
            || !trackBoxes.some(function (entry) { return entry.box.checked; });
          audioAppendBtn.disabled = running || !one || !audioSel.value;
          audioReplaceBtn.disabled = running || !one || !audioSel.value;
          subtitleBtn.disabled = running || !one || !subSel.value;
          extractBtn.textContent = running ? '处理中…' : '提取全部轨道';
          extractSelectedBtn.textContent = running ? '处理中…' : '提取选中轨道';
          removeBtn.textContent = running ? '处理中…' : '删除选中轨道';
        }
        actionRefreshers.push(sync);

        function fillSelect(select, items, emptyText) {
          select.replaceChildren();
          if (!items.length) {
            select.appendChild(h('option', { value: '' }, emptyText));
            select.disabled = true;
            return;
          }
          select.disabled = false;
          items.forEach(function (item) {
            select.appendChild(h('option', {
              value: item.path, title: item.name
            }, item.name));
          });
        }

        function loadExtras() {
          Promise.all([
            api('/api/tools/video/extras?kind=audio'),
            api('/api/tools/video/extras?kind=subtitle')
          ]).then(function (results) {
            fillSelect(audioSel, results[0].items || [],
              '（工作目录内无音频文件）');
            fillSelect(subSel, results[1].items || [],
              '（工作目录内无字幕文件）');
            sync();
          }).catch(function () { sync(); });
        }

        function loadTracks() {
          var path = currentPath();
          trackBoxes = [];
          if (!path) {
            infoHost.replaceChildren(
              h('div', { class: 'muted small' }, '先在表格勾选 1 个视频。'));
            tableHost.replaceChildren();
            sync();
            return;
          }
          setLoading(infoHost, '正在读取轨道…');
          tableHost.replaceChildren();
          api('/api/tools/video/tracks?path=' + encodeURIComponent(path))
            .then(function (data) {
              infoHost.replaceChildren(
                h('div', { class: 'muted small' }, data.note || ''));
              var tracks = data.tracks || [];
              if (!tracks.length) {
                tableHost.replaceChildren(
                  empty('该视频没有可提取的音轨或字幕轨。'));
                sync();
                return;
              }
              var head = h('tr', null,
                h('th', { style: 'width:36px' }, ''),
                h('th', null, '序号'), h('th', null, '类型'),
                h('th', null, '编码'), h('th', null, '语言'),
                h('th', null, '标题'));
              var body = h('tbody');
              tracks.forEach(function (track) {
                var box = h('input', { type: 'checkbox' });
                box.addEventListener('change', sync);
                trackBoxes.push({ box: box, index: track.index });
                body.appendChild(h('tr', null,
                  h('td', null, box),
                  h('td', { class: 'num' }, track.index),
                  h('td', null, track.kind === 'audio' ? '音轨' : '字幕'),
                  h('td', null, track.codec || '-'),
                  h('td', null, track.language || '-'),
                  h('td', { class: 'ellipsis' }, track.title || '-')));
              });
              tableHost.replaceChildren(h('div', { class: 'table-wrap' },
                h('table', { class: 'db-table' },
                  h('thead', null, head), body)));
              sync();
            }).catch(function (error) {
              setError(infoHost, error, loadTracks);
            });
        }

        reloadBtn.addEventListener('click', function () {
          loadExtras();
          loadTracks();
        });
        extractBtn.addEventListener('click', function () {
          var path = currentPath();
          if (!path) return;
          runOp('/api/tools/video/tracks/extract', { path: path }, '提取轨道');
        });
        extractSelectedBtn.addEventListener('click', function () {
          var path = currentPath();
          if (!path) return;
          var indices = trackBoxes.filter(function (entry) {
            return entry.box.checked;
          }).map(function (entry) { return entry.index; });
          if (!indices.length) {
            toast('请先勾选要提取的轨道', 'warning');
            return;
          }
          runOp('/api/tools/video/tracks/extract',
            { path: path, indices: indices }, '提取选中轨道');
        });
        removeBtn.addEventListener('click', function () {
          var path = currentPath();
          if (!path) return;
          var indices = trackBoxes.filter(function (entry) {
            return entry.box.checked;
          }).map(function (entry) { return entry.index; });
          if (!indices.length) {
            toast('请先勾选要删除的轨道', 'warning');
            return;
          }
          runOp('/api/tools/video/tracks/remove',
            { path: path, indices: indices }, '删除轨道');
        });
        audioAppendBtn.addEventListener('click', function () {
          var path = currentPath();
          if (!path || !audioSel.value) return;
          runOp('/api/tools/video/audio/add', {
            path: path, audio: audioSel.value, replace: false
          }, '追加音轨');
        });
        audioReplaceBtn.addEventListener('click', function () {
          var path = currentPath();
          if (!path || !audioSel.value) return;
          runOp('/api/tools/video/audio/add', {
            path: path, audio: audioSel.value, replace: true
          }, '替换音轨');
        });
        subtitleBtn.addEventListener('click', function () {
          var path = currentPath();
          if (!path || !subSel.value) return;
          runOp('/api/tools/video/subtitle/add', {
            path: path, subtitle: subSel.value
          }, '添加字幕');
        });

        loadTracks();
        loadExtras();
        sync();
      }

      function renderMetadataPanel() {
        var infoHost = h('div');
        var inputs = {};
        var originalRotation = 0;
        var metadataPath = '';
        var loadedPath = '';
        var metadataLoading = false;
        var editing = false;
        var reloadBtn = h('button', { class: 'btn', type: 'button' }, '刷新');
        var editBtn = h('button', { class: 'btn', type: 'button' }, '编辑标签');
        var writeBtn = h('button', { class: 'btn primary', type: 'button' }, '写入元数据');
        tabHost.appendChild(h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '先在表格勾选 1 个视频；写入生成 <文件名>_meta 新文件，源视频保留。'),
          reloadBtn, editBtn, writeBtn));
        var form = h('div', { class: 'video-metadata-form' });
        [['title', '标题'], ['comment', '备注'], ['artist', '作者'],
         ['date', '日期']].forEach(function (pair) {
          inputs[pair[0]] = h('input', {
            class: 'input', placeholder: pair[1], title: pair[1],
            'aria-label': pair[1], maxlength: '500'
          });
          form.appendChild(inputs[pair[0]]);
        });
        tabHost.appendChild(infoHost);
        form.classList.add('hidden');
        tabHost.appendChild(form);

        function currentPath() {
          var paths = selectedPaths();
          return paths.length === 1 ? paths[0] : '';
        }

        function sync() {
          var path = currentPath();
          if (path !== metadataPath) loadMeta();
          reloadBtn.disabled = running || metadataLoading || !path;
          editBtn.disabled = running || metadataLoading || !path || loadedPath !== path;
          writeBtn.disabled = running || metadataLoading || !path || loadedPath !== path;
          Object.keys(inputs).forEach(function (key) {
            inputs[key].disabled = running || metadataLoading || !path || !editing;
          });
          writeBtn.textContent = running ? '处理中…' : '写入元数据';
          editBtn.textContent = editing ? '收起标签' : '编辑标签';
          form.classList.toggle('hidden', !editing);
        }
        actionRefreshers.push(sync);

        function showSummary(lines, path) {
          var summary = Array.isArray(lines) && lines.length ? lines : [path || ''];
          infoHost.replaceChildren(...summary.map(function (line) {
            return h('div', { class: 'video-metadata-line', style: 'overflow-wrap:anywhere' },
              String(line || ''));
          }));
        }

        function loadMeta() {
          var path = currentPath();
          metadataPath = path;
          loadedPath = '';
          editing = false;
          if (!path) {
            metadataLoading = false;
            Object.keys(inputs).forEach(function (key) { inputs[key].value = ''; });
            infoHost.replaceChildren(
              h('div', { class: 'muted small' }, '先在表格勾选 1 个视频。'));
            sync();
            return;
          }
          metadataLoading = true;
          sync();
          setLoading(infoHost, '正在读取元数据…');
          api('/api/tools/video/metadata?path=' + encodeURIComponent(path))
            .then(function (data) {
              if (currentPath() !== path || metadataPath !== path) return;
              var tags = data.tags || {};
              Object.keys(inputs).forEach(function (key) {
                inputs[key].value = tags[key] || '';
              });
              originalRotation = Number(data.rotation || 0);
              loadedPath = path;
              metadataLoading = false;
              showSummary(data.summary_lines, path);
              sync();
            }).catch(function (error) {
              if (currentPath() !== path || metadataPath !== path) return;
              metadataLoading = false;
              setError(infoHost, error, loadMeta);
              sync();
            });
        }

        editBtn.addEventListener('click', function () {
          if (!loadedPath || loadedPath !== currentPath()) return;
          editing = !editing;
          sync();
        });
        reloadBtn.addEventListener('click', loadMeta);
        writeBtn.addEventListener('click', function () {
          var path = currentPath();
          if (!path) return;
          var tags = {};
          Object.keys(inputs).forEach(function (key) {
            tags[key] = inputs[key].value.trim();
          });
          runOp('/api/tools/video/metadata/write', {
            path: path, tags: tags, rotation: originalRotation
          }, '写入元数据');
        });

        loadMeta();
        sync();
      }

      function renderTab() {
        tabHost.replaceChildren();
        actionRefreshers = [];
        cutEditorRefresh = null;
        if (state.video.tab === 'compress') renderCompressPanel();
        else if (state.video.tab === 'merge') renderMergePanel();
        else if (state.video.tab === 'cut') renderCutPanel();
        else if (state.video.tab === 'snapshot') renderSnapshotPanel();
        else if (state.video.tab === 'tracks') renderTracksPanel();
        else if (state.video.tab === 'metadata') renderMetadataPanel();
        else renderConvertPanel();
        updateButtons();
      }

      function showOpResult(job) {
        var result = job.result || {};
        var rows = result.results || [];
        resultHost.replaceChildren();
        if (rows.length) {
          var labels = {
            lossless: '无损封装', skip: '已存在跳过',
            encode: '重新编码', encode_fallback: '重编码'
          };
          var head = h('tr', null,
            h('th', null, '文件'), h('th', null, '结果'),
            h('th', null, '输出'), h('th', null, '说明'));
          var body = h('tbody');
          rows.forEach(function (row) {
            var note = row.error || '';
            if (!note && row.before && row.after) {
              note = fmtBytes(row.before) + ' → ' + fmtBytes(row.after);
            }
            if (!note) note = labels[row.mode] || row.mode || '-';
            body.appendChild(h('tr', null,
              h('td', null, row.file || '-'),
              h('td', null, row.ok ? '成功' : '失败'),
              h('td', { class: 'muted small' }, row.output || '-'),
              h('td', { class: 'muted small' }, note)));
          });
          resultHost.appendChild(h('div', {
            class: 'card', style: 'margin-top:12px'
          },
            h('div', { class: 'row-title', style: 'margin-bottom:8px' },
              result.summary || '处理结果'),
            h('div', { class: 'table-wrap' },
              h('table', { class: 'db-table' }, h('thead', null, head), body))));
          return;
        }
        var lines = [];
        if (result.output) lines.push('输出：' + result.output);
        if (result.folder) lines.push('输出文件夹：' + result.folder);
        if (result.outputs && result.outputs.length) {
          lines.push('输出：' + result.outputs.slice(0, 30).join('、') +
            (result.outputs.length > 30
              ? ' 等 ' + result.outputs.length + ' 个文件' : ''));
        }
        if (result.problems && result.problems.length) {
          lines.push('参数差异提示：' + result.problems.slice(0, 5).join('；'));
        }
        if (!lines.length) return;
        resultHost.appendChild(h('div', {
          class: 'card', style: 'margin-top:12px'
        },
          h('div', { class: 'row-title', style: 'margin-bottom:8px' },
            result.summary || '处理结果'),
          h('div', { class: 'muted small' }, lines.join('；'))));
      }

      draw();
      renderTab();
    }).catch(function (error) {
      setError(host, error, function () { renderVideo(host); });
    });
  }

  function renderSubtitle(host) {
    host.replaceChildren();
    var resultHost = h('div');
    setLoading(host, '正在读取字幕文件…');
    Promise.all([
      api('/api/tools/subtitle/overview'),
      api('/api/tools/subtitle/sources?limit=300'),
      api('/api/tools/subtitle/settings')
    ]).then(function (results) {
      var overview = results[0];
      var sources = results[1];
      var subtitleSettings = results[2];
      host.replaceChildren();
      if (!overview.has_work_dir) {
        host.appendChild(empty('尚未设置工作目录。请先在桌面端「全局设置」中配置工作目录。'));
        return;
      }
      var stats = h('div', { class: 'grid cols-4', style: 'margin-bottom:12px' });
      stats.appendChild(statCard('字幕文件', (sources.total_is_lower_bound ? '至少 ' : '') + fmtNumber(sources.total), '本次安全识别'));
      var outputStat = statCard('输出位置', subtitleOutputLabel(), '与桌面端一致');
      stats.appendChild(outputStat);
      stats.appendChild(statCard('已列出', fmtNumber(sources.items.length),
        sources.truncated ? '本次前 ' + sources.items.length + ' 个' : '本次全部'));
      stats.appendChild(statCard('转换', '只生成新文件', '同名输出会跳过'));
      host.appendChild(stats);
      if (sources.limited || overview.limited) host.appendChild(h('div', { class: 'card small', role: 'status', style: 'margin-bottom:12px' },
        '扫描未完成：数量是已安全识别的下界；受保护或无法核验的项目已排除。请缩小工作目录后刷新，不代表其余文件不存在。'));
      host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'muted small' }, overview.note || '')));
      var selected = state.subtitle.selected;
      var chosen = state.subtitle.formats;
      var available = (subtitleSettings.formats || []).map(function (item) { return item.key; });
      chosen.clear();
      (subtitleSettings.selected_formats || []).forEach(function (key) { chosen.add(key); });
      if (!chosen.size) available.forEach(function (key) { chosen.add(key); });
      var known = new Set(sources.items.map(function (item) { return item.path; }));
      Array.from(selected).forEach(function (path) {
        if (!known.has(path)) selected.delete(path);
      });

      var formatCard = h('div', { class: 'card', style: 'margin-bottom:12px' });
      formatCard.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '输出格式'));
      var formatBoxes = [];
      (subtitleSettings.formats || []).forEach(function (item) {
        var box = h('input', { type: 'checkbox', checked: chosen.has(item.key) });
        formatBoxes.push({ key: item.key, input: box });
        box.addEventListener('change', function () {
          if (box.checked) chosen.add(item.key);
          else if (chosen.size <= 1) {
            box.checked = true;
            toast('请至少保留一种输出格式', 'warning');
            return;
          } else chosen.delete(item.key);
          persistSettings().catch(function () {});
          updateButtons();
        });
        formatCard.appendChild(h('label', {
          class: 'muted small', style: 'margin-right:14px'
        }, box, ' ' + item.label));
      });
      host.appendChild(formatCard);

      var sameDir = h('input', {
        type: 'checkbox', checked: subtitleSettings.use_same_dir === true
      });
      var dateFolder = h('input', {
        type: 'checkbox', checked: subtitleSettings.use_date_folder === true
      });
      var settingsStatus = h('span', { class: 'muted small' }, '字幕设置已加载');
      var locationCard = h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '输出位置'),
        h('div', { class: 'toolbar' },
          h('label', { class: 'check small' }, sameDir, ' 转换后放到原文件目录'),
          h('label', { class: 'check small' }, dateFolder, ' 统一导出目录按日期分文件夹'),
          settingsStatus));
      host.appendChild(locationCard);

      var selectedLabel = h('span', { class: 'muted small' });
      var selectAll = h('input', { type: 'checkbox' });
      var convert = h('button', { class: 'btn primary', type: 'button' }, '转换选中字幕');
      var rescan = h('button', { class: 'btn', type: 'button' }, '刷新');
      var remove = h('button', { class: 'btn danger', type: 'button' }, '删除选中');
      host.appendChild(h('div', { class: 'toolbar' },
        h('label', { class: 'muted small' }, selectAll, ' 全选'),
        selectedLabel, h('span', { style: 'flex:1' }), rescan, remove, convert));

      var jobHost = h('div');
      var listHost = h('div');
      host.appendChild(jobHost);
      host.appendChild(listHost);
      host.appendChild(resultHost);

      var running = false;
      var deleting = false;
      var savingSettings = false;
      var settingsSave = Promise.resolve();
      var columns = [
        { key: 'name', label: '文件名' },
        { key: 'dir', label: '目录' },
        { key: 'size', label: '大小' },
        { key: 'mtime', label: '修改时间' }
      ];

      function updateButtons() {
        convert.disabled = running || deleting || savingSettings || selected.size === 0 || chosen.size === 0;
        convert.textContent = running ? '转换中…' : '转换选中字幕';
        remove.disabled = subtitleSettings.can_delete !== true || running || deleting || savingSettings || selected.size === 0;
        remove.textContent = deleting ? '正在移入恢复备份…' : '移入恢复备份';
        remove.title = '原件改名为同目录可恢复备份，保留全部内容';
        rescan.disabled = running || deleting || savingSettings;
        selectAll.disabled = running || deleting || savingSettings;
        listHost.querySelectorAll('input[type=checkbox]').forEach(function (control) { control.disabled = running || deleting || savingSettings; });
        sameDir.disabled = running || deleting || savingSettings;
        dateFolder.disabled = running || deleting || savingSettings;
        formatBoxes.forEach(function (entry) {
          entry.input.disabled = running || deleting || savingSettings;
        });
        selectedLabel.textContent = '已选 ' + selected.size + ' 个 · '
          + chosen.size + ' 种格式';
        selectAll.checked = sources.items.length > 0
          && selected.size === sources.items.length;
        selectAll.indeterminate = selected.size > 0
          && selected.size < sources.items.length;
      }

      function persistSettings() {
        if (savingSettings) return settingsSave;
        var payload = {
          selected_formats: Array.from(chosen),
          use_same_dir: sameDir.checked,
          use_date_folder: dateFolder.checked
        };
        savingSettings = true;
        updateButtons();
        settingsStatus.textContent = '正在保存设置…';
        settingsSave = settingsSave.catch(function () {})
          .then(function () {
            return post('/api/tools/subtitle/settings', payload);
          }).then(function (saved) {
            subtitleSettings = saved;
            var updatedOutputStat = statCard('输出位置', subtitleOutputLabel(), '与桌面端一致');
            outputStat.replaceWith(updatedOutputStat);
            outputStat = updatedOutputStat;
            settingsStatus.textContent = '字幕设置已保存';
          }).catch(function (error) {
            settingsStatus.textContent = '设置保存失败';
            chosen.clear();
            (subtitleSettings.selected_formats || []).forEach(function (key) {
              chosen.add(key);
            });
            sameDir.checked = subtitleSettings.use_same_dir === true;
            dateFolder.checked = subtitleSettings.use_date_folder === true;
            formatBoxes.forEach(function (entry) {
              entry.input.checked = chosen.has(entry.key);
            });
            toast('字幕设置保存失败：' + error.message, 'error');
            throw error;
          }).finally(function () {
            savingSettings = false;
            updateButtons();
          });
        return settingsSave;
      }

      function subtitleOutputLabel() {
        if (subtitleSettings.use_same_dir === true) return '原文件同目录';
        return subtitleSettings.use_date_folder === true
          ? '统一导出目录/字幕/日期' : '统一导出目录/字幕';
      }

      sameDir.addEventListener('change', function () {
        persistSettings().catch(function () {});
      });
      dateFolder.addEventListener('change', function () {
        persistSettings().catch(function () {});
      });

      function draw() {
        if (!sources.items.length) {
          listHost.replaceChildren(empty('工作目录下没有支持的字幕文件。'));
          updateButtons();
          return;
        }
        var rows = sortRows(sources.items, columns, state.subtitle);
        var head = h('tr', null, h('th', { style: 'width:36px' }, ''));
        columns.forEach(function (column) {
          var mark = state.subtitle.order === column.key
            ? (state.subtitle.asc ? ' ↑' : ' ↓') : '';
          head.appendChild(h('th', {
            class: 'sortable',
            onclick: function () {
              cycleSort(state.subtitle, column.key);
              draw();
            }
          }, column.label + mark));
        });
        var body = h('tbody');
        rows.forEach(function (item) {
          var check = h('input', {
            type: 'checkbox', checked: selected.has(item.path)
          });
          check.addEventListener('change', function () {
            if (check.checked) selected.add(item.path);
            else selected.delete(item.path);
            updateButtons();
          });
          body.appendChild(h('tr', null,
            h('td', null, check),
            h('td', null, item.name || '-'),
            h('td', { class: 'muted small' }, item.dir || '-'),
            h('td', { class: 'num' }, fmtBytes(item.size)),
            h('td', null, item.mtime || '-')));
        });
        listHost.replaceChildren(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, head), body)));
        updateButtons();
      }

      selectAll.addEventListener('change', function () {
        selected.clear();
        if (selectAll.checked) {
          sources.items.forEach(function (item) { selected.add(item.path); });
        }
        draw();
      });
      rescan.addEventListener('click', function () {
        selected.clear();
        renderSubtitle(host);
      });
      remove.addEventListener('click', function () {
        if (subtitleSettings.can_delete !== true || running || deleting || savingSettings || !selected.size) return;
        var paths = Array.from(selected);
        deleting = true;
        updateButtons();
        post('/api/tools/subtitle/delete/preview', { paths: paths }).then(function (plan) {
          if (!host.isConnected) return;
          if (plan.mode !== 'backup_move' || typeof plan.plan_id !== 'string' || !/^[0-9a-f]{64}$/.test(plan.plan_id)) throw new Error('移除预览不可用，请刷新后重试');
          if (!window.confirm('将以下 ' + plan.count + ' 个字幕文件移入可恢复备份？\n\n'
              + (plan.items || []).map(function (item) { return item.path + ' · ' + fmtBytes(item.bytes); }).join('\n')
              + '\n\n' + plan.note + '\n\n多个文件逐个处理；中途失败会保留已完成部分。确认继续？')) {
            deleting = false; updateButtons(); return;
          }
          return post('/api/tools/subtitle/delete', { plan_id: plan.plan_id, confirmed: true }).then(function (data) {
            watchJob(jobHost, data.job, function () {}, { cancelable: true, onSettled: function (job) {
              if (!host.isConnected) return;
              deleting = false;
              var result = job.result || {};
              var removedPaths = new Set();
              resultHost.replaceChildren(h('div', { class: 'row-title', style: 'margin:12px 0 8px' },
                result.summary || job.error || '移除未完成，请刷新并核对源文件'));
              if (result.error) resultHost.appendChild(h('div', { class: 'muted small' }, result.error));
              if (result.note) resultHost.appendChild(h('div', { class: 'muted small' }, result.note));
              (result.results || []).forEach(function (item) {
                if (item.removed === true) { removedPaths.add(item.file); selected.delete(item.file); }
                resultHost.appendChild(h('div', { class: 'card small', style: 'margin:6px 0;overflow-wrap:anywhere' },
                  h('div', null, item.file + (item.ok ? ' · 已移入恢复备份' : ' · 请核对状态')),
                  item.backup ? h('div', null, '恢复路径：' + item.backup) : null,
                  item.error ? h('div', null, item.error) : null));
              });
              sources.items = sources.items.filter(function (item) { return !removedPaths.has(item.path); });
              draw();
            } });
          });
          }).catch(function (error) {
            if (!host.isConnected) return;
            deleting = false;
            updateButtons();
            toast('移入恢复备份失败：' + error.message, 'error');
          });
      });
      convert.addEventListener('click', function () {
        if (!selected.size || !chosen.size || running) return;
        var paths = Array.from(selected);
        var formats = Array.from(chosen);
        running = true;
        updateButtons();
        persistSettings().then(function () {
          return post('/api/tools/subtitle/convert', {
            paths: paths, formats: formats
          });
        }).then(function (data) {
          watchJob(jobHost, data.job, function (job) {
            running = false;
            updateButtons();
            var summary = job.result && job.result.summary
              ? job.result.summary : '转换完成';
            toast(summary, 'success');
            showResult(job);
            selected.clear();
            draw();
          }, {
            cancelable: true,
            onSettled: function (job) {
              running = false;
              updateButtons();
              if (job.status === 'cancelled') {
                toast('字幕转换已取消', 'info');
              }
            }
          });
        }).catch(function (error) {
          running = false;
          updateButtons();
          toast('转换失败：' + error.message, 'error');
        });
      });
      draw();
    }).catch(function (error) {
      setError(host, error, function () { renderSubtitle(host); });
    });

    function showResult(job) {
      var result = job.result || {};
      var rows = result.results || [];
      if (!rows.length) return;
      var head = h('tr', null,
        h('th', null, '文件'), h('th', null, '结果'),
        h('th', null, '输出 / 跳过 / 错误'));
      var body = h('tbody');
      rows.forEach(function (row) {
        var extra = [];
        if (row.outputs && row.outputs.length) {
          extra.push('输出：' + row.outputs.join('、'));
        }
        if (row.skipped && row.skipped.length) {
          extra.push('跳过同名：' + row.skipped.join('、'));
        }
        if (row.error) extra.push(row.error);
        body.appendChild(h('tr', null,
          h('td', null, row.file || '-'),
          h('td', null, row.ok ? '成功' : '失败'),
          h('td', { class: 'muted small' }, extra.join('；') || '-')));
      });
      resultHost.replaceChildren(h('div', {
        class: 'card', style: 'margin-top:12px'
      },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          result.summary || '转换结果'),
        h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, head), body))));
    }
  }

  function renderDayCounter(host) {
    var generation = ++dayCounterRenderGeneration;
    var model = state.day_counter;
    var events = [];
    var requestSerial = 0;
    function current() {
      return host.isConnected && state.route === 'day_counter'
        && generation === dayCounterRenderGeneration;
    }

    var search = h('input', { class: 'input day-counter-search', type: 'search',
      value: model.search, placeholder: '搜索事件或备注', 'aria-label': '搜索事件或备注' });
    var filters = h('div', { class: 'day-counter-filters', role: 'group', 'aria-label': '日期筛选' });
    var summary = h('span', { class: 'muted small day-counter-summary', role: 'status' });
    var listHost = h('div', { class: 'day-counter-list', 'aria-live': 'polite' });
    var batchButton = h('button', { class: 'btn', type: 'button' }, '批量录入');
    var addButton = h('button', { class: 'btn primary', type: 'button' }, '添加事件');
    var filterButtons = Object.create(null);
    [['all', '全部'], ['upcoming', '即将'], ['past', '已过']].forEach(function (item) {
      var button = h('button', { class: 'btn day-counter-filter', type: 'button',
        'aria-pressed': model.filter === item[0] ? 'true' : 'false' }, item[1]);
      button.addEventListener('click', function () {
        if (!current()) return;
        model.filter = item[0];
        Object.keys(filterButtons).forEach(function (key) {
          filterButtons[key].setAttribute('aria-pressed', key === model.filter ? 'true' : 'false');
        });
        drawList();
      });
      filterButtons[item[0]] = button;
      filters.appendChild(button);
    });
    var toolbar = h('div', { class: 'toolbar day-counter-toolbar' },
      search, batchButton, addButton,
      h('div', { class: 'day-counter-overview' }, filters, summary));
    host.replaceChildren(toolbar, listHost);

    search.addEventListener('input', function () {
      if (!current()) return;
      model.search = search.value;
      drawList();
    });
    addButton.addEventListener('click', function () { if (current()) openEditor(null); });
    batchButton.addEventListener('click', function () { if (current()) openBatch(); });

    function countdown(days) {
      var period = days === 0 ? 'today' : days > 0 ? 'upcoming' : 'past';
      return h('div', { class: 'day-counter-count day-counter-' + period },
        days === 0 ? '今天' : [days > 0 ? '还有 ' : '已过 ', h('strong', null, Math.abs(days)), ' 天']);
    }

    function matches(event) {
      if (model.filter === 'upcoming' && event.days_left < 0) return false;
      if (model.filter === 'past' && event.days_left >= 0) return false;
      var query = String(model.search || '').trim().toLocaleLowerCase('zh-CN');
      if (!query) return true;
      return (event.title + '\n' + event.note).toLocaleLowerCase('zh-CN').indexOf(query) >= 0;
    }

    function drawList() {
      if (!current()) return;
      var upcoming = events.filter(function (event) { return event.days_left >= 0; }).length;
      summary.textContent = '共 ' + events.length + ' 个 · 即将 ' + upcoming
        + ' 个 · 已过 ' + (events.length - upcoming) + ' 个';
      var visible = events.filter(matches);
      if (!visible.length) {
        var emptyCard = h('div', { class: 'day-counter-empty' },
          h('div', { class: 'card-title' }, events.length ? '没有符合当前条件的事件' : '还没有倒数日'),
          h('div', { class: 'muted small' }, events.length
            ? '可清除搜索内容或切换筛选。' : '添加一个目标日期，开始记录剩余天数。'));
        if (events.length) {
          var clearButton = h('button', { class: 'btn day-counter-clear', type: 'button' }, '清除筛选');
          clearButton.addEventListener('click', function () {
            model.search = ''; model.filter = 'all'; search.value = '';
            filterButtons.all.click();
          });
          emptyCard.appendChild(clearButton);
        } else {
          emptyCard.appendChild(h('button', { class: 'btn primary day-counter-clear',
            type: 'button', onclick: function () { openEditor(null); } }, '添加事件'));
        }
        listHost.replaceChildren(emptyCard);
        return;
      }
      var rows = document.createDocumentFragment();
      visible.forEach(function (event) {
        var details = h('div', { class: 'day-counter-details' },
          h('div', { class: 'day-counter-heading' },
            event.pinned ? h('span', { class: 'day-counter-badge' }, '置顶') : null,
            h('span', { class: 'day-counter-title', title: event.title }, event.title)),
          h('div', { class: 'muted day-counter-meta' },
            h('time', { class: 'day-counter-date', datetime: event.date }, event.date),
            event.note ? h('span', { class: 'day-counter-note', title: event.note }, event.note) : null));
        var pin = h('button', { class: 'btn day-counter-action', type: 'button',
          'aria-pressed': event.pinned ? 'true' : 'false',
          title: event.pinned ? '取消置顶' : '置顶' }, event.pinned ? '取消置顶' : '置顶');
        var edit = h('button', { class: 'btn day-counter-action', type: 'button' }, '编辑');
        var remove = h('button', { class: 'btn danger day-counter-action', type: 'button' }, '删除');
        var actions = h('div', { class: 'day-counter-actions' }, pin, edit, remove);
        var card = h('article', { class: 'day-counter-item' }, details, countdown(event.days_left), actions);
        pin.addEventListener('click', function () {
          if (!current() || pin.disabled) return;
          pin.disabled = true;
          post('/api/day-counter/events/pin', { id: event.id, pinned: !event.pinned })
            .then(function () {
              if (!current()) return;
              toast(event.pinned ? '已取消置顶' : '已置顶', 'success');
              loadEvents();
            })
            .catch(function (error) {
              if (!current()) return;
              pin.disabled = false;
              toast('更新置顶失败：' + error.message, 'error');
            });
        });
        edit.addEventListener('click', function () { if (current()) openEditor(event); });
        remove.addEventListener('click', function () {
          if (!current() || remove.disabled) return;
          openDeleteConfirmation(event);
        });
        rows.appendChild(card);
      });
      listHost.replaceChildren(rows);
    }

    function openBatch() {
      var dialog = h('dialog', { class: 'day-counter-dialog day-counter-batch',
        'aria-labelledby': 'dayCounterBatchTitle' });
      var source = h('textarea', { class: 'input', rows: '5', required: true, spellcheck: 'false',
        'aria-describedby': 'dayBatchHint dayBatchError',
        placeholder: '春日音乐会 | 2027-04-18 | 城市剧场\n出发旅行 | 2027-05-01' });
      var message = h('div', { class: 'day-counter-field-error', id: 'dayBatchError', role: 'alert', hidden: true });
      var heading = h('div', { class: 'row-title', role: 'status' });
      var rows = h('div', { class: 'day-batch-rows', 'aria-label': '录入预览' });
      var preview = h('button', { class: 'btn', type: 'button' }, '预览');
      var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
      var confirm = h('button', { class: 'btn primary', type: 'button' }, '确认录入');
      dialog.append(
        h('div', { id: 'dayCounterBatchTitle', class: 'day-counter-dialog-title' }, '批量录入倒数日'),
        h('div', { class: 'day-batch-section' },
          h('label', { class: 'day-counter-field' }, h('strong', null, '事件清单 *'),
            h('span', { class: 'small' }, '每行填名称、日期和可选备注。可从表格粘贴，或用 | 分隔。'), source),
          message, h('div', { class: 'muted small', id: 'dayBatchHint' },
            '* 为必填。同名同日跳过，清单内重复时保留第一条。')),
        h('div', { class: 'day-batch-section' }, heading, rows),
        h('div', { class: 'day-counter-dialog-footer' }, preview, cancel, confirm));
      host.appendChild(dialog);
      var plan = null;
      var busy = false;
      var revision = 0;
      function active() { return current() && dialog.open && dialog.isConnected; }
      function invalidate() {
        revision++;
        plan = null;
        preview.disabled = !source.value.trim();
        preview.textContent = '预览';
        confirm.disabled = true;
        confirm.textContent = '确认录入';
        cancel.textContent = '取消';
        source.removeAttribute('aria-invalid');
        message.hidden = true;
        message.textContent = '';
        heading.textContent = '录入预览';
        rows.replaceChildren(h('div', { class: 'muted small' }, '粘贴清单后点击「预览」，核对结果再确认录入。'));
      }
      function showError(text) {
        message.textContent = text;
        message.hidden = false;
        source.setAttribute('aria-invalid', 'true');
        source.focus();
      }
      function locate(line) {
        var start = 0;
        for (var i = 1; i < line; i++) start = source.value.indexOf('\n', start) + 1;
        var end = source.value.indexOf('\n', start);
        source.focus();
        source.setSelectionRange(start, end < 0 ? source.value.length : end);
        // setSelectionRange alone leaves the selected line off-screen in long, wrapped lists.
        var measure = source.cloneNode(false);
        measure.style.cssText = 'position:absolute;visibility:hidden;height:0;min-height:0;overflow:hidden';
        measure.style.width = source.clientWidth + 2 * source.clientLeft + 'px';
        measure.value = source.value.slice(0, start) + 'x';
        source.parentNode.appendChild(measure);
        source.scrollTop = measure.scrollHeight - source.clientHeight / 2;
        measure.remove();
      }
      function renderPlan(data) {
        if (!data || !Array.isArray(data.rows) || !data.rows.length || typeof data.problem !== 'string'
            || typeof data.preview_id !== 'string' || ![data.new, data.skipped, data.errors].every(Number.isSafeInteger)
            || data.rows.length !== data.new + data.skipped + data.errors) {
          throw new Error('预览结果不完整，请重新预览');
        }
        heading.textContent = '待新增 ' + data.new + ' 条 · 跳过 ' + data.skipped + ' 条 · 需修改 ' + data.errors + ' 条';
        var firstError = null;
        rows.replaceChildren();
        data.rows.forEach(function (row) {
          if (!row || !Number.isSafeInteger(row.line) || ['new', 'duplicate', 'error'].indexOf(row.status) < 0
              || typeof row.message !== 'string' || (row.status !== 'error' && (typeof row.title !== 'string'
                || typeof row.date !== 'string' || typeof row.note !== 'string'))) {
            throw new Error('预览行不完整，请重新预览');
          }
          var item = h('button', { class: 'day-batch-row day-batch-' + row.status, type: 'button',
            title: '定位到清单第 ' + row.line + ' 行', onclick: function () { locate(row.line); } },
            h('span', { class: 'small' }, '第 ' + row.line + ' 行'), h('strong', null, row.message));
          if (row.status === 'error') {
            if (!firstError) firstError = { line: row.line, element: item };
          } else {
            item.append(h('span', null, row.date), h('span', null, row.title, row.note ? ' · ' + row.note : ''));
          }
          rows.appendChild(item);
        });
        rows.scrollTop = 0;
        if (data.problem) {
          showError(data.problem);
          if (firstError) {
            rows.scrollTop = firstError.element.offsetTop - rows.offsetTop;
            locate(firstError.line);
          }
          return;
        }
        if (!data.preview_id || data.new < 1 || data.errors || firstError) throw new Error('请重新核对清单后预览');
        plan = data;
        confirm.textContent = '确认录入 ' + data.new + ' 条';
        confirm.disabled = false;
      }
      source.addEventListener('input', invalidate);
      preview.addEventListener('click', function () {
        if (!active() || busy || preview.disabled) return;
        invalidate();
        var request = revision;
        preview.disabled = true;
        preview.textContent = '预览中…';
        post('/api/day-counter/events/batch/preview', { text: source.value }).then(function (data) {
          if (!active() || request !== revision) return;
          preview.textContent = '预览';
          preview.disabled = false;
          renderPlan(data);
        }).catch(function (error) {
          if (!active() || request !== revision) return;
          invalidate();
          showError('预览失败，请检查清单。' + error.message);
        });
      });
      function close() { dialog.close(); dialog.remove(); }
      function requestClose() {
        if (busy) return;
        if (source.value.trim() && cancel.textContent !== '放弃修改') {
          invalidate();
          cancel.textContent = '放弃修改';
          message.hidden = false;
          message.textContent = '清单尚未录入，再次点击「放弃修改」可关闭。';
          cancel.focus();
          return;
        }
        close();
      }
      cancel.addEventListener('click', requestClose);
      dialog.addEventListener('cancel', function (event) { event.preventDefault(); requestClose(); });
      confirm.addEventListener('click', function () {
        if (!active() || busy || confirm.disabled || !plan) return;
        busy = true;
        source.readOnly = preview.disabled = confirm.disabled = cancel.disabled = true;
        confirm.textContent = '录入中…';
        post('/api/day-counter/events/batch/append', {
          text: source.value, preview_id: plan.preview_id, confirmed: true
        }).then(function (result) {
          if (!active()) return;
          if (!result || result.added !== plan.new || result.skipped !== plan.skipped) {
            throw new Error('结果未核实，请刷新核对已有事件');
          }
          close();
          toast('已新增 ' + result.added + ' 条，跳过 ' + result.skipped + ' 条重复事件', 'success');
          loadEvents();
        }).catch(function (error) {
          if (!active()) return;
          source.readOnly = cancel.disabled = busy = false;
          invalidate();
          showError('录入结果未确认，请核对后重新预览。' + error.message);
        });
      });
      invalidate();
      dialog.showModal();
      source.focus();
    }

    function openDeleteConfirmation(event) {
      var dialog = h('dialog', { class: 'day-counter-dialog day-counter-confirm',
        'aria-labelledby': 'dayCounterDeleteTitle' });
      var status = h('div', { class: 'day-counter-form-status', role: 'status' });
      var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
      var remove = h('button', { class: 'btn danger', type: 'button' }, '删除');
      dialog.append(
        h('div', { class: 'day-counter-dialog-title', id: 'dayCounterDeleteTitle' },
          '删除「' + event.title + '」？'),
        h('div', { class: 'small' }, '只会从本机倒数日清单移除此事件。'),
        status, h('div', { class: 'day-counter-dialog-footer' }, cancel, remove));
      host.appendChild(dialog);
      function close() { dialog.close(); dialog.remove(); }
      cancel.addEventListener('click', close);
      dialog.addEventListener('cancel', function (dialogEvent) {
        dialogEvent.preventDefault();
        close();
      });
      remove.addEventListener('click', function () {
        if (!current() || remove.disabled) return;
        remove.disabled = true;
        post('/api/day-counter/events/delete', { id: event.id })
          .then(function () {
            if (!current() || !dialog.isConnected) return;
            close(); toast('倒数日已删除', 'success'); loadEvents();
          }).catch(function (error) {
            if (!current() || !dialog.isConnected) return;
            remove.disabled = false;
            status.textContent = '删除倒数日失败：' + error.message;
          });
      });
      dialog.showModal();
      cancel.focus();
    }

    function openEditor(event) {
      var original = event ? { title: event.title, date: event.date, note: event.note }
        : { title: '', date: '', note: '' };
      var dialog = h('dialog', { class: 'day-counter-dialog', 'aria-labelledby': 'dayCounterDialogTitle' });
      var titleInput = h('input', { class: 'input', type: 'text', maxlength: '160',
        value: original.title, autocomplete: 'off', required: true });
      var dateInput = h('input', { class: 'input', type: 'date', value: original.date, required: true });
      var noteInput = h('textarea', { class: 'input', maxlength: '1000', rows: '4' }, original.note);
      var titleError = h('div', { class: 'day-counter-field-error', role: 'alert' });
      var dateError = h('div', { class: 'day-counter-field-error', role: 'alert' });
      var noteError = h('div', { class: 'day-counter-field-error', role: 'alert' });
      var status = h('div', { class: 'day-counter-form-status', role: 'status' });
      var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
      var save = h('button', { class: 'btn primary', type: 'button' }, '保存');
      var form = h('div', { class: 'day-counter-form' },
        h('label', { class: 'day-counter-field' },
          h('span', null, '事件名称 *'), titleInput, titleError),
        h('label', { class: 'day-counter-field' },
          h('span', null, '目标日期 *'), dateInput, dateError),
        h('label', { class: 'day-counter-field' },
          h('span', null, '备注'), noteInput, noteError));
      var footer = h('div', { class: 'day-counter-dialog-footer' }, cancel, save);
      dialog.appendChild(h('div', { class: 'day-counter-dialog-title', id: 'dayCounterDialogTitle' },
        event ? '编辑倒数日' : '添加倒数日'));
      dialog.append(form, status, footer);
      host.appendChild(dialog);
      function dirty() {
        return titleInput.value !== original.title || dateInput.value !== original.date
          || noteInput.value !== original.note;
      }
      function finish() { dialog.close(); dialog.remove(); }
      function requestClose() {
        if (dirty() && cancel.textContent !== '放弃修改') {
          cancel.textContent = '放弃修改';
          status.textContent = '尚未保存修改，再次点「放弃修改」可关闭。';
          cancel.focus();
          return;
        }
        finish();
      }
      cancel.addEventListener('click', requestClose);
      dialog.addEventListener('cancel', function (dialogEvent) {
        dialogEvent.preventDefault();
        requestClose();
      });
      dialog.addEventListener('click', function (clickEvent) {
        if (clickEvent.target === dialog) requestClose();
      });
      function fieldError(input, label, message) {
        label.textContent = message;
        label.hidden = !message;
        if (message) input.setAttribute('aria-invalid', 'true');
        else input.removeAttribute('aria-invalid');
      }
      save.addEventListener('click', function () {
        if (!current() || save.disabled) return;
        fieldError(titleInput, titleError, '');
        fieldError(dateInput, dateError, '');
        fieldError(noteInput, noteError, '');
        status.textContent = '';
        var title = titleInput.value.trim();
        var note = noteInput.value.trim();
        if (!title || Array.from(title).length > 80) {
          fieldError(titleInput, titleError, '事件名称不能为空且最多 80 个字符。');
          titleInput.focus(); return;
        }
        if (!/^\d{4}-\d{2}-\d{2}$/.test(dateInput.value)) {
          fieldError(dateInput, dateError, '请选择有效的目标日期。');
          dateInput.focus(); return;
        }
        if (Array.from(note).length > 500) {
          fieldError(noteInput, noteError, '备注最多 500 个字符。');
          noteInput.focus(); return;
        }
        save.disabled = true;
        var payload = { title: title, date: dateInput.value, note: note,
          pinned: event ? !!event.pinned : false };
        if (event) payload.id = event.id;
        post('/api/day-counter/events/save', payload).then(function () {
          if (!current() || !dialog.isConnected) return;
          finish(); toast('倒数日已保存', 'success'); loadEvents();
        }).catch(function (error) {
          if (!current() || !dialog.isConnected) return;
          save.disabled = false;
          var message = error.message || '请检查输入后重试。';
          if (message.indexOf('事件名称') === 0) fieldError(titleInput, titleError, message);
          else if (message.indexOf('目标日期') === 0) fieldError(dateInput, dateError, message);
          else if (message.indexOf('备注') === 0) fieldError(noteInput, noteError, message);
          else status.textContent = '保存倒数日失败：' + message;
        });
      });
      dialog.showModal();
      titleInput.focus();
    }

    function loadEvents() {
      var serial = ++requestSerial;
      // Keep the list's height until the new order is ready, even when scrolled far down.
      if (!events.length) setLoading(listHost, '正在读取倒数日…');
      listHost.inert = true;
      listHost.setAttribute('aria-busy', 'true');
      api('/api/day-counter/events').then(function (data) {
        if (!current() || serial !== requestSerial) return;
        if (!data || !Array.isArray(data.events)) throw new Error('倒数日列表结果不完整，请刷新重试');
        events = data.events.map(function (event) {
          if (!event || typeof event.id !== 'string' || typeof event.title !== 'string'
              || typeof event.date !== 'string' || typeof event.note !== 'string'
              || typeof event.pinned !== 'boolean' || !Number.isInteger(event.days_left)) {
            throw new Error('倒数日列表结果不完整，请刷新重试');
          }
          return event;
        });
        drawList();
      }).catch(function (error) {
        if (!current() || serial !== requestSerial) return;
        setError(listHost, error, loadEvents);
      }).finally(function () {
        if (!current() || serial !== requestSerial) return;
        listHost.inert = false;
        listHost.removeAttribute('aria-busy');
      });
    }
    loadEvents();
  }
  function renderCalendar(host) {
    var generation = ++calendarRenderGeneration;
    var requestSerial = 0;
    var viewVersion = 0;
    function currentCalendar() {
      return host.isConnected && state.route === 'calendar' && generation === calendarRenderGeneration;
    }
    function validDate(value) {
      if (typeof value !== 'string' || !/^20\d{2}-\d{2}-\d{2}$/.test(value)) return null;
      var parts = value.split('-').map(Number);
      var date = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
      return date.getUTCFullYear() === parts[0] && date.getUTCMonth() === parts[1] - 1
        && date.getUTCDate() === parts[2] ? parts : null;
    }
    function count(value) { return Number.isSafeInteger(value) && value >= 0 ? value : 0; }
    function incomplete(value) {
      return value.incomplete === true || value.limited === true || value.total_is_lower_bound === true;
    }
    host.replaceChildren();
    setLoading(host, '正在扫描日期文件夹…');
    api('/api/tools/calendar/days').then(function (data) {
      if (!currentCalendar()) return;
      if (!data || !Array.isArray(data.days)) throw new Error('日期目录结果不完整，请刷新重试');
      var rows = data.days.map(function (day) {
        if (!day || typeof day.folder !== 'string' || !day.folder) throw new Error('日期目录结果不完整，请刷新重试');
        return { folder: day.folder, date: typeof day.date === 'string' ? day.date : '',
          parts: validDate(day.date), files: count(day.files), size: count(day.size),
          incomplete: incomplete(day) || day.files_is_lower_bound === true || day.size_is_lower_bound === true,
          error: typeof day.error === 'string' ? day.error : Array.isArray(day.errors) && day.errors.length ? '目录有跳过项' : '',
          handle: typeof day.handle === 'string' && day.handle.length <= 2048
            && /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}$/.test(day.handle) ? day.handle : '' };
      });
      host.replaceChildren();
      var partial = incomplete(data) || rows.some(function (row) { return row.incomplete || row.error; });
      var stats = h('div', { class: 'grid cols-3', style: 'margin-bottom:12px' },
        statCard('目录', fmtNumber(rows.length), '本次已载入'),
        statCard('文件', fmtNumber(rows.reduce(function (sum, row) { return sum + row.files; }, 0)), partial ? '已读取下限' : '已载入目录合计'),
        statCard('总大小', fmtBytes(rows.reduce(function (sum, row) { return sum + row.size; }, 0)), partial ? '已读取下限' : '已载入目录合计'));
      host.appendChild(stats);
      if (partial || count(data.skipped)) host.appendChild(h('div', { class: 'card muted small', role: 'status', style: 'margin-bottom:12px' },
        '本次结果不完整或有目录被跳过，统计仅含已读取部分。' + (data.note || '请缩小目录规模后刷新，或在桌面端查看。')));
      if (!rows.length) {
        host.appendChild(empty(partial ? '本次未读取到可显示的日期目录，请核对扫描提示后刷新。' : '工作目录下没有日期文件夹。'));
        return;
      }
      var byDate = Object.create(null);
      rows.forEach(function (row) {
        if (row.parts) (byDate[row.date] || (byDate[row.date] = [])).push(row);
      });
      var years = Array.from(new Set(rows.filter(function (row) { return row.parts; }).map(function (row) { return row.parts[0]; }))).sort(function (a, b) { return b - a; });
      var cal = state.calendar;
      if (years.indexOf(cal.year) < 0 || ['year', 'month', 'days'].indexOf(cal.level) < 0) {
        cal.level = 'year'; cal.year = null; cal.month = null; cal.date = ''; cal.day = '';
      }
      if (cal.level === 'days' && !byDate[cal.date]) { cal.level = 'month'; cal.date = ''; cal.day = ''; }
      // A fresh overview may describe another root with the same folder name.
      cal.day = '';
      var navHost = h('div', { class: 'card', style: 'margin-bottom:12px', dataset: { calendarNavigation: '' } });
      var listHost = h('div');
      var details = h('details', { class: 'card', style: 'margin-bottom:12px' },
        h('summary', { style: 'cursor:pointer;margin-bottom:8px' }, '日期目录列表 · ' + rows.length), listHost);
      var invalid = rows.filter(function (row) { return !row.parts; });
      details.open = cal.listOpen === true || invalid.length > 0;
      details.addEventListener('toggle', function () { if (currentCalendar() && details.isConnected) cal.listOpen = details.open; });
      var filesHost = h('div', { 'aria-live': 'polite', dataset: { calendarFiles: '' } });
      host.appendChild(navHost);
      if (invalid.length) host.appendChild(h('div', { class: 'muted small', style: 'margin-bottom:8px' },
        invalid.length + ' 个目录日期无效，已保留在目录列表中。'));
      host.appendChild(details); host.appendChild(filesHost);

      var redrawList = function () {};
      function focusNavigation() {
        var button = navHost.querySelector('[data-calendar-date][aria-pressed="true"]')
          || navHost.querySelector('[data-calendar-level] button:not(:disabled)');
        if (button) button.focus();
      }
      function move(level, year, month, date) {
        requestSerial++;
        cal.level = level; cal.year = year == null ? null : year;
        cal.month = month == null ? null : month; cal.date = date || ''; cal.day = '';
        filesHost.replaceChildren(); drawNavigation(); redrawList();
      }
      function chooseFolder(row) {
        if (!currentCalendar() || !row.handle) return;
        if (row.parts) {
          cal.level = 'days'; cal.year = row.parts[0]; cal.month = row.parts[1]; cal.date = row.date;
        } else {
          cal.level = 'year'; cal.year = null; cal.month = null; cal.date = '';
        }
        cal.day = row.folder; drawNavigation(); redrawList(); loadDay(row);
      }
      function drawNavigation() {
        if (!currentCalendar()) return;
        var version = ++viewVersion;
        function navButton(label, action, attributes) {
          return h('button', Object.assign({ class: 'btn', type: 'button', onclick: function (event) {
            if (!currentCalendar() || version !== viewVersion || !event.currentTarget.isConnected || event.currentTarget.disabled) return;
            action();
            if (currentCalendar() && version !== viewVersion) focusNavigation();
          } }, attributes || {}), label);
        }
        var bar = h('div', { class: 'toolbar', style: 'flex-wrap:wrap;margin-bottom:12px' });
        bar.appendChild(navButton('返回', function () {
          if (cal.level === 'days') move('month', cal.year);
          else move('year');
        }, { disabled: cal.level === 'year', 'aria-label': '日历返回上一级' }));
        bar.appendChild(navButton('年份', function () { move('year'); }, { class: 'btn ghost mini', 'aria-current': cal.level === 'year' ? 'page' : null }));
        if (cal.year) bar.appendChild(navButton(cal.year + ' 年', function () { move('month', cal.year); },
          { class: 'btn ghost mini', 'aria-current': cal.level === 'month' ? 'page' : null }));
        if (cal.level === 'days') bar.appendChild(h('span', { class: 'row-title' }, cal.month + ' 月'));
        var grid = h('div', { style: 'display:grid;gap:6px;grid-template-columns:repeat(' + (cal.level === 'days' ? '7' : cal.level === 'month' ? '4' : '3') + ',minmax(0,1fr))',
          dataset: { calendarLevel: cal.level } });
        if (cal.level === 'year') {
          years.forEach(function (year) {
            var yearRows = rows.filter(function (row) { return row.parts && row.parts[0] === year; });
            var dateCount = new Set(yearRows.map(function (row) { return row.date; })).size;
            var button = navButton(year + ' 年', function () { move('month', year); },
              { style: 'min-width:0;min-height:72px;white-space:normal;display:flex;flex-direction:column;gap:4px', dataset: { calendarYear: String(year) } });
            button.appendChild(h('span', { class: 'small' }, dateCount + ' 天 · ' + yearRows.length + ' 目录')); grid.appendChild(button);
          });
        } else if (cal.level === 'month') {
          for (var m = 1; m <= 12; m++) (function (month) {
            var monthRows = rows.filter(function (row) { return row.parts && row.parts[0] === cal.year && row.parts[1] === month; });
            var button = navButton(month + ' 月', function () { move('days', cal.year, month); },
              { disabled: !monthRows.length, style: 'min-width:0;min-height:72px;padding:6px;white-space:normal;display:flex;flex-direction:column;gap:4px',
                dataset: { calendarMonth: String(month) } });
            button.appendChild(h('span', { class: 'small' }, monthRows.length ? new Set(monthRows.map(function (row) { return row.date; })).size + ' 天' : '无数据'));
            grid.appendChild(button);
          })(m);
        } else {
          ['周一', '周二', '周三', '周四', '周五', '周六', '周日'].forEach(function (label) {
            grid.appendChild(h('div', { class: 'muted small', style: 'text-align:center;padding:4px 0' }, label));
          });
          var start = (new Date(Date.UTC(cal.year, cal.month - 1, 1)).getUTCDay() + 6) % 7;
          var length = new Date(Date.UTC(cal.year, cal.month, 0)).getUTCDate();
          for (var blank = 0; blank < start; blank++) grid.appendChild(h('div', { 'aria-hidden': 'true' }));
          for (var n = 1; n <= length; n++) (function (dayNumber) {
            var key = cal.year + '-' + String(cal.month).padStart(2, '0') + '-' + String(dayNumber).padStart(2, '0');
            var group = byDate[key] || [];
            var label = key + ' · ' + group.length + ' 个目录';
            var button = navButton(String(dayNumber), function () {
              move('days', cal.year, cal.month, key);
              if (group.length === 1) chooseFolder(group[0]);
            }, { disabled: !group.length, class: 'btn' + (cal.date === key ? ' primary' : ''),
              style: 'min-width:0;min-height:64px;padding:4px;white-space:normal;display:flex;flex-direction:column;gap:4px',
              title: label, 'aria-label': label, 'aria-pressed': cal.date === key ? 'true' : 'false', dataset: { calendarDate: key } });
            button.appendChild(h('span', { class: 'small', style: 'max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' }, group.length ? group.length + ' 项' : '—'));
            grid.appendChild(button);
          })(n);
        }
        navHost.replaceChildren(bar, grid);
        if (!years.length) navHost.appendChild(empty('没有可归入日历的有效日期，请查看下面的目录列表。'));
        if (cal.date && byDate[cal.date]) {
          var groupHost = h('div', { style: 'margin-top:12px;display:grid;gap:6px', dataset: { calendarFolders: cal.date } },
            h('div', { class: 'row-title' }, cal.date + ' · ' + byDate[cal.date].length + ' 个目录'));
          byDate[cal.date].forEach(function (row) {
            groupHost.appendChild(navButton(row.folder + ' · ' + fmtNumber(row.files) + ' 文件 · ' + fmtBytes(row.size) + (row.incomplete ? '（部分）' : ''),
              function () { chooseFolder(row); }, { class: 'btn' + (cal.day === row.folder ? ' primary' : ''), title: row.folder,
                disabled: !row.handle, style: 'min-width:0;max-width:100%;white-space:normal;overflow-wrap:anywhere;text-align:left', dataset: { calendarFolder: row.folder } }));
          }); navHost.appendChild(groupHost);
        }
      }
      function drawTable(parent, records, columns, order, weights, directory) {
        var page = 1, tableVersion = 0;
        function draw(focusKey) {
          if (!currentCalendar() || !parent.isConnected) return;
          var version = ++tableVersion;
          function active() { return currentCalendar() && parent.isConnected && version === tableVersion; }
          var head = h('tr'), focusButton;
          columns.forEach(function (column) {
            var selected = order.order === column.key;
            var button = h('button', { class: 'btn ghost mini', type: 'button', style: 'max-width:100%;padding:3px 0;white-space:normal',
              title: column.label, onclick: function (event) {
                if (!active() || !event.currentTarget.isConnected) return;
                cycleSort(order, column.key); page = 1; draw(column.key);
              } }, column.label + (selected ? order.asc ? ' ↑' : ' ↓' : ''));
            if (column.key === focusKey) focusButton = button;
            head.appendChild(h('th', { 'aria-sort': selected ? order.asc ? 'ascending' : 'descending' : 'none' }, button));
          });
          var sorted = sortRows(records, columns, order), pages = Math.max(1, Math.ceil(sorted.length / 200));
          page = Math.min(page, pages);
          var body = h('tbody');
          sorted.slice((page - 1) * 200, page * 200).forEach(function (row) {
            var tr = h('tr', { class: directory && cal.day === row.folder ? 'active' : null });
            columns.forEach(function (column) {
              var value = column.key === 'size' ? fmtBytes(row.size) : column.key === 'files' ? fmtNumber(row.files) : row[column.key] || '-';
              var cell = h('td', { class: 'ellipsis', title: String(value) });
              if (directory && column.key === 'folder') {
                var button = h('button', { class: 'btn ghost mini', type: 'button', title: row.folder, disabled: !row.handle,
                  style: 'max-width:100%;padding:3px 0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap',
                  onclick: function (event) { if (active() && event.currentTarget.isConnected) { chooseFolder(row); focusNavigation(); } } }, row.folder);
                cell.appendChild(button);
                cell.appendChild(h('div', { class: 'muted small ellipsis', title: row.error || '' },
                  (row.parts ? row.date : '日期无效') + (row.incomplete ? ' · 部分统计' : '') + (row.error ? ' · 有跳过项' : '') + (!row.handle ? ' · 请刷新重新核验' : '')));
              } else cell.textContent = String(value);
              tr.appendChild(cell);
            }); body.appendChild(tr);
          });
          var table = h('table', { class: 'db-table', style: 'min-width:0;table-layout:fixed', 'aria-label': directory ? '日期目录列表' : '当天文件' }, h('thead', null, head), body);
          var wrap = h('div', { class: 'table-wrap' }, table);
          var footer = h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' },
            h('span', { class: 'muted small' }, '第 ' + page + ' / ' + pages + ' 页 · 已载入 ' + records.length + ' 条'), h('span', { class: 'spacer' }));
          if (pages > 1) [['首页', 1, page === 1], ['上一页', page - 1, page === 1], ['下一页', page + 1, page === pages], ['末页', pages, page === pages]].forEach(function (item) {
            footer.appendChild(h('button', { class: 'btn mini', type: 'button', disabled: item[2],
              onclick: function (event) { if (active() && event.currentTarget.isConnected) { page = item[1]; draw(); } } }, item[0]));
          });
          parent.replaceChildren(wrap, footer);
          weights = weights.slice(); columnTools(table, footer, columns, records, weights, { menuHost: wrap });
          if (focusButton) focusButton.focus();
        }
        draw(); return draw;
      }
      function loadDay(row) {
        if (!currentCalendar() || cal.day !== row.folder || !row.handle) return;
        var serial = ++requestSerial;
        function currentDay() { return currentCalendar() && serial === requestSerial && cal.day === row.folder; }
        setLoading(filesHost, '正在读取当天文件…');
        api('/api/tools/calendar/day?folder=' + encodeURIComponent(row.handle)).then(function (day) {
          if (!currentDay()) return;
          if (!day || day.folder !== row.folder || !Array.isArray(day.files)) throw new Error('当天文件结果不完整，请重试');
          var partial = incomplete(day);
          var title = row.folder + ' · ' + (partial ? '至少 ' : '') + fmtNumber(count(day.total)) + ' 个文件';
          var card = h('div', { class: 'card' }, h('div', { class: 'row-title', style: 'margin-bottom:8px;overflow-wrap:anywhere' }, title));
          if (day.truncated || partial || count(day.skipped)) card.appendChild(h('div', { class: 'muted small', style: 'margin-bottom:8px' },
            '本次显示 ' + day.files.length + ' 个文件，结果有截断或跳过；' + (day.note || '请在桌面端查看完整目录。')));
          var tableHost = h('div'); card.appendChild(tableHost); filesHost.replaceChildren(card);
          if (!day.files.length) tableHost.appendChild(empty(partial ? '本次没有可显示的文件，请核对扫描提示后重试。' : '该目录内没有可显示的普通文件。'));
          else drawTable(tableHost, day.files, [{ key: 'name', label: '文件名' }, { key: 'size', label: '大小' }, { key: 'mtime', label: '修改时间' }],
            { order: '', asc: true }, [3, 1.2, 2], false);
        }).catch(function (error) {
          if (!currentDay()) return;
          setError(filesHost, error, function () { if (currentDay()) loadDay(row); });
        });
      }
      drawNavigation();
      redrawList = drawTable(listHost, rows, [{ key: 'folder', label: '日期目录' }, { key: 'files', label: '文件' }, { key: 'size', label: '大小' }], cal, [3, 1, 1.5], true);
    }).catch(function (error) {
      if (currentCalendar()) setError(host, error, function () { if (currentCalendar()) renderCalendar(host); });
    });
  }

  function renderLauncherSettings(panel, onSaved) {
    var rows = [], revision = '', fields = {}, busy = true, loaded = false;
    var list = h('div');
    var note = h('div', { class: 'muted small', style: 'margin:8px 0' });
    var status = h('span', { class: 'muted small', 'aria-live': 'polite' }, '正在读取快捷项设置…');
    var add = h('button', { class: 'btn', type: 'button' }, '新增快捷项');
    var save = h('button', { class: 'btn primary', type: 'button' }, '保存快捷项');
    var reload = h('button', { class: 'btn', type: 'button' }, '重新读取');
    var maxItems = 128;
    panel.appendChild(h('div', { class: 'row-title' }, '快捷项管理'));
    panel.appendChild(note); panel.appendChild(list);
    panel.appendChild(h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' }, add, reload,
      h('span', { style: 'flex:1' }), status, save));
    function lock() {
      list.querySelectorAll('input,select,button').forEach(function (control) { control.disabled = busy; });
      add.disabled = busy || !loaded || rows.length >= maxItems;
      save.disabled = busy || !loaded; reload.disabled = busy;
    }
    function draw() {
      list.replaceChildren();
      rows.forEach(function (row, index) {
        var box = h('div', { class: 'card', style: 'margin-top:8px' });
        var name = h('input', { class: 'input grow', value: row.name,
          maxlength: (fields.name || {}).max_length || 256, 'aria-label': '快捷项名称' + (index + 1) });
        var type = h('select', { class: 'select', 'aria-label': '快捷项类型' + (index + 1) });
        var typeSpec = fields.type || {};
        (typeSpec.values || []).forEach(function (value, i) { type.appendChild(h('option', { value: value }, (typeSpec.labels || [])[i] || value)); });
        type.value = row.type;
        name.addEventListener('input', function () { row.name = name.value; });
        type.addEventListener('change', function () { row.type = type.value; });
        function move(offset) {
          if (busy || index + offset < 0 || index + offset >= rows.length) return;
          rows.splice(index, 1); rows.splice(index + offset, 0, row); draw();
        }
        var up = h('button', { class: 'btn mini', type: 'button', 'aria-label': '快捷项上移' + (index + 1) }, '↑');
        var down = h('button', { class: 'btn mini', type: 'button', 'aria-label': '快捷项下移' + (index + 1) }, '↓');
        var remove = h('button', { class: 'btn mini', type: 'button' }, '移除此快捷项');
        up.addEventListener('click', function () { move(-1); }); down.addEventListener('click', function () { move(1); });
        remove.addEventListener('click', function () { if (!busy) { rows.splice(index, 1); draw(); } });
        box.appendChild(h('div', { class: 'toolbar', style: 'flex-wrap:wrap' }, name, type, up, down, remove));
        ['target', 'icon'].forEach(function (key) {
          var spec = fields[key] || {};
          var replace = h('input', { type: 'checkbox', checked: row['replace_' + key] === true });
          var input = h('input', { class: 'input', value: row[key] || '',
            style: 'width:100%;min-width:0', maxlength: spec.max_length || 4096,
            'aria-label': (spec.label || key) + (index + 1),
            placeholder: key === 'target' ? '输入运行 WebUI 电脑上的程序路径或 HTTP(S) 链接' : '输入运行 WebUI 电脑上的图片路径' });
          function syncTarget() { input.readOnly = replace.checked !== true; }
          replace.addEventListener('change', function () { row['replace_' + key] = replace.checked; syncTarget(); });
          input.addEventListener('input', function () { row[key] = input.value; });
          box.appendChild(h('div', { class: 'small', style: 'margin-top:8px;overflow-wrap:anywhere' },
            (key === 'target' ? '当前目标：' : '当前图标：') + (row[key + '_label'] || '未设置')));
          box.appendChild(h('label', { class: 'check small' }, replace, ' 替换' + (key === 'target' ? '目标' : '图标') + '（勾选后留空会清除）'));
          box.appendChild(input); syncTarget();
        });
        var linked = h('input', { type: 'checkbox', checked: row.linked });
        linked.addEventListener('change', function () { row.linked = linked.checked; });
        box.appendChild(h('label', { class: 'check small', style: 'margin-top:8px' }, linked, ' ' + ((fields.linked || {}).label || '桌面启动时跟随进程树')));
        list.appendChild(box);
      });
      if (!rows.length && loaded) list.appendChild(empty('当前没有快捷项，可新增后保存。'));
      lock();
    }
    function load() {
      busy = true; lock(); status.textContent = '正在读取快捷项设置…';
      api('/api/tools/launcher/settings').then(function (data) {
        if (!panel.isConnected) return;
        fields = data.fields || {}; revision = data.revision; maxItems = data.max_items || 128;
        rows = (data.items || []).map(function (item) { return Object.assign({}, item); });
        loaded = true; note.textContent = data.note || ''; status.textContent = '编辑后保存；移除和排序在保存后生效。';
      }).catch(function (error) { if (panel.isConnected) status.textContent = '快捷项读取失败：' + error.message; })
        .finally(function () { if (panel.isConnected) { busy = false; draw(); } });
    }
    add.addEventListener('click', function () {
      if (busy || !loaded || rows.length >= maxItems) return;
      rows.push({ source_index: null, name: '', type: 'app', linked: true, replace_target: true, replace_icon: false }); draw();
    });
    reload.addEventListener('click', function () {
      if (!busy && (!loaded || window.confirm('重新读取会丢弃当前未保存的快捷项修改，是否继续？'))) load();
    });
    save.addEventListener('click', function () {
      if (busy || !loaded) return;
      if (!window.confirm('保存当前 ' + rows.length + ' 个快捷项及其顺序？已移除的条目将从列表删除。保存不会启动程序或打开链接。')) return;
      var items = rows.map(function (row) {
        var item = { source_index: row.source_index, name: row.name, type: row.type, linked: row.linked };
        ['target', 'icon'].forEach(function (key) { if (row['replace_' + key]) item[key] = row[key] || ''; });
        return item;
      });
      busy = true; lock(); status.textContent = '正在核对并保存快捷项…';
      post('/api/tools/launcher/settings', { revision: revision, confirmed: true, items: items }).then(function () {
        if (panel.isConnected) { toast('快捷项已保存', 'success'); onSaved(); }
      }).catch(function (error) {
        if (panel.isConnected) status.textContent = '保存失败，当前修改已保留：' + error.message;
      }).finally(function () { if (panel.isConnected) { busy = false; lock(); } });
    });
    lock(); load();
  }

  function renderLauncher(host) {
    var generation = ++launcherRenderGeneration;
    function currentLauncher() {
      return host.isConnected && state.route === 'launcher' && generation === launcherRenderGeneration;
    }
    host.replaceChildren();
    setLoading(host, '正在读取快捷项…');
    api('/api/tools/launcher/overview').then(function (data) {
      if (!currentLauncher()) return;
      host.replaceChildren();
      var settingsPanel = h('div', { class: 'card', style: 'margin-bottom:12px' });
      host.appendChild(settingsPanel);
      renderLauncherSettings(settingsPanel, function () { if (currentLauncher()) renderLauncher(host); });
      if (!data.total) {
        host.appendChild(empty('尚未配置快捷项。请在上方新增并保存。'));
        return;
      }
      host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'muted small' }, data.note || '')));
      var head = h('tr', null,
        h('th', { class: 'num', style: 'width:44px' }, '#'), h('th', null, '名称'),
        h('th', { style: 'width:48px' }, '类型'), h('th', { style: 'width:34%' }, '路径状态'),
        h('th', { style: 'width:100px' }, '操作'));
      var body = h('tbody');
      (data.items || []).forEach(function (item) {
        var actionCell = h('td', null);
        var reason = item.blocked_reason || '';
        if (item.type === 'link') {
          var openBtn = h('button', {
            class: 'btn', type: 'button'
          }, '打开链接');
          openBtn.disabled = !item.exists || typeof item.url !== 'string' || !/^https?:\/\//i.test(item.url);
          openBtn.addEventListener('click', function () {
            if (!currentLauncher() || openBtn.disabled) return;
            window.open(item.url, '_blank', 'noopener');
            toast('已在新标签打开：' + (item.name || ''), 'success');
          });
          actionCell.appendChild(openBtn);
        } else {
          var launchHandle = item.launch_handle;
          var used = false;
          var launchable = item.exists === true && item.launchable === true
            && Number.isInteger(item.index) && item.index >= 1 && item.index <= 128
            && typeof launchHandle === 'string' && /^[A-Za-z0-9_-]{43}$/.test(launchHandle);
          var launchBtn = h('button', {
            class: 'btn', type: 'button'
          }, '启动');
          var launchNote = h('div', { class: 'muted small', 'aria-live': 'polite',
            style: 'max-width:280px;white-space:normal;overflow-wrap:anywhere' });
          launchBtn.disabled = !launchable;
          launchBtn.addEventListener('click', function () {
            if (!currentLauncher() || launchBtn.disabled || used || !launchable) return;
            if (!window.confirm(
              '将在运行 WebUI 的电脑上启动「' + (item.name || '') + '」。\n'
              + '不会在你当前设备的浏览器中打开。\n确定吗？')) {
              return;
            }
            if (!currentLauncher() || launchBtn.disabled || used) return;
            used = true;
            launchBtn.disabled = true;
            launchBtn.textContent = '已提交';
            launchNote.textContent = '正在发送启动请求…';
            post('/api/tools/launcher/launch', { index: item.index - 1, launch_handle: launchHandle })
              .then(function (result) {
                if (!currentLauncher()) return;
                if (!result || result.ok !== true || result.mode !== 'app') {
                  throw new Error('未核实启动结果，请先检查主机状态');
                }
                launchNote.textContent = '已发出请求。如需再次启动，请先核对主机状态，再刷新重新确认。';
                toast(result.message || '已发出启动请求', 'success');
              })
              .catch(function (error) {
                if (!currentLauncher()) return;
                launchNote.textContent = '本次确认已使用。请先检查主机状态，再刷新重新确认。';
                toast('启动结果未核实：' + error.message, 'error');
              });
          });
          actionCell.appendChild(launchBtn);
          actionCell.appendChild(launchNote);
        }
        body.appendChild(h('tr', null,
          h('td', { class: 'num' }, item.index),
          h('td', { class: 'ellipsis', title: item.name || '-' }, item.name || '-'),
          h('td', null, item.type === 'link' ? '链接' : '软件'),
          h('td', { style: 'white-space:normal;overflow-wrap:anywhere;max-width:320px' },
            reason || (item.exists ? '可用' : '未核验')),
          actionCell));
      });
      host.appendChild(h('div', { class: 'table-wrap' },
        h('table', { class: 'db-table', style: 'min-width:0;table-layout:fixed' }, h('thead', null, head), body)));
    }).catch(function (error) {
      if (!currentLauncher()) return;
      setError(host, error, function () { renderLauncher(host); });
    });
  }

  var migrateRenderGeneration = 0;
  function renderMigrate(host) {
    var generation = ++migrateRenderGeneration;
    function currentMigrate() {
      return host.isConnected && state.route === 'migrate' && generation === migrateRenderGeneration;
    }
    var migration = state.migrate;
    if (migration.activity && migration.activity.kind === 'confirm') migration.activity = null;
    var jobHost = h('div', { id: 'migrateJob' });
    var resultHost = h('div', { id: 'migrateResults' });
    var refreshButtons = [], normalControls = [];
    var normalSync = function () {}, conflictSync = function () {}, conflictInvalidate = function () {};
    function busy() { return !!migration.activity; }
    function syncLocks() {
      if (!currentMigrate()) return;
      refreshButtons.forEach(function (button) { button.disabled = busy(); });
      normalControls.forEach(function (control) { control.disabled = busy(); });
      normalSync(); conflictSync();
    }
    function refreshMigrate() {
      if (!currentMigrate() || busy()) return;
      conflictInvalidate(); migration.selected.clear(); migration.preflightHandle = '';
      renderMigrate(host);
    }
    function watchMigration(operation) {
      if (!currentMigrate() || !jobHost.isConnected || !operation || !operation.job || operation.watcher === generation) return;
      operation.watcher = generation;
      watchJob(jobHost, operation.job, null, {
        cancelable: true, preserveCancelledProgress: true, preserveErrorProgress: true, clearPollErrorOnSuccess: true,
        onSettled: function (job) {
          if (migration.activity !== operation) return;
          if (operation.kind === 'conflict') migration.lastConflictJob = job;
          else migration.lastMigrationJob = job;
          migration.activity = null;
          if (migration.refreshActivity) migration.refreshActivity();
        },
        onPollError: function (error, retry) {
          if (!currentMigrate() || migration.activity !== operation) return;
          var button = h('button', { class: 'btn', type: 'button' }, '重试读取任务状态');
          button.addEventListener('click', function () {
            if (!currentMigrate() || !button.isConnected || migration.activity !== operation) return;
            button.remove(); retry();
          });
          jobHost.appendChild(button);
        }
      });
    }
    migration.refreshActivity = function () {
      if (!currentMigrate() || !jobHost.isConnected) return;
      showResults(); syncLocks(); watchMigration(migration.activity);
    };
    migration.preflightHandle = '';
    host.replaceChildren();
    setLoading(host, '正在只读预检迁移目录…');
    api('/api/tools/migrate/scan').then(function (scan) {
      if (!currentMigrate()) return;
      validatePreflight(scan);
      var preflight = scan.preflight;
      state.migrate.preflightHandle = preflight.handle || '';
      var overview = { has_work_dir: preflight.source_ready, has_target_dir: preflight.target_ready,
        target_dir: preflight.target_label, note: '复制保留源文件，剪切移动并在迁移后清理空目录；同名文件跳过并计入重复，不覆盖目标。目标目录可在「全局设置 → 目录设置」里修改。执行只接受本次完整预检句柄；配置、目录或句柄变化后必须刷新预检。' };
      host.replaceChildren();
      drawPreflight(scan);
      host.appendChild(jobHost); host.appendChild(resultHost);
      showResults(); watchMigration(migration.activity); syncLocks();
      if (!overview.has_work_dir) {
        host.appendChild(empty('工作目录未能安全读取，请检查「全局设置 → 目录设置」后刷新。'));
        return;
      }
      if (!overview.has_target_dir) {
        host.appendChild(empty('迁移目标未能安全读取，请检查「全局设置 → 目录设置」后刷新。'));
        return;
      }
      if (preflight.status === 'blocked') return;
      var stats = h('div', { class: 'grid cols-3', style: 'margin-bottom:12px' });
      stats.appendChild(statCard('日期文件夹', (preflight.folders_complete ? '' : '≥ ') + fmtNumber(scan.total), '本次已读取'));
      var selectedCount = 0;
      var selectedSize = 0;
      var selectedSizeComplete = true;
      scan.folders.forEach(function (item) {
        if (item.is_today) { selectedCount++; selectedSize += item.size; selectedSizeComplete = selectedSizeComplete && item.stats_complete; }
      });
      stats.appendChild(statCard('默认勾选（当天）', fmtNumber(selectedCount),
        (selectedSizeComplete ? '' : '≥ ') + fmtBytes(selectedSize)));
      stats.appendChild(statCard('目标目录', overview.target_dir || '-', '桌面端设置'));
      host.appendChild(stats);
      host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'muted small' }, overview.note || '')));
      if (!scan.folders.length) {
        host.appendChild(empty(preflight.complete ? '工作目录下没有日期文件夹。'
          : '本次未读取到日期文件夹。预检不完整，不能据此判断没有日期文件夹；请检查上方提示后刷新。'));
        return;
      }

      var selected = state.migrate.selected;
      var mode = state.migrate.mode;
      var known = new Set(scan.folders.map(function (item) { return item.folder; }));
      Array.from(selected).forEach(function (name) {
        if (!known.has(name)) selected.delete(name);
      });
      if (!selected.size) {
        scan.folders.forEach(function (item) {
          if (item.is_today) selected.add(item.folder);
        });
      }

      var copyRadio = h('input', { type: 'radio', name: 'migrate-mode', checked: mode === 'copy' });
      var moveRadio = h('input', { type: 'radio', name: 'migrate-mode', checked: mode === 'move' });
      copyRadio.addEventListener('change', function () { if (currentMigrate() && copyRadio.isConnected && !busy() && copyRadio.checked) { state.migrate.mode = 'copy'; conflictInvalidate(); updateButtons(); } });
      moveRadio.addEventListener('change', function () { if (currentMigrate() && moveRadio.isConnected && !busy() && moveRadio.checked) { state.migrate.mode = 'move'; conflictInvalidate(); updateButtons(); } });
      var selectedLabel = h('span', { class: 'muted small' });
      var selectAll = h('input', { type: 'checkbox' });
      var runBtn = h('button', { class: 'btn primary', type: 'button' }, '开始迁移');
      var rescan = h('button', { class: 'btn', type: 'button' }, '刷新');
      refreshButtons.push(rescan); normalControls.push(copyRadio, moveRadio, selectAll);
      host.appendChild(h('div', { class: 'toolbar', style: 'flex-wrap:wrap' },
        h('label', { class: 'muted small' }, copyRadio, ' 复制（保留源）'),
        h('label', { class: 'muted small' }, moveRadio, ' 剪切（移动）'),
        h('span', { style: 'flex:1' }),
        h('label', { class: 'muted small' }, selectAll, ' 全选'),
        selectedLabel, rescan, runBtn));

      var listHost = h('div');
      host.appendChild(jobHost);
      host.appendChild(listHost);
      host.appendChild(resultHost);

      var columns = [
        { key: 'date', label: '日期' },
        { key: 'files', label: '文件' },
        { key: 'size', label: '大小' }
      ];

      function updateButtons() {
        runBtn.disabled = busy() || selected.size === 0
          || !state.migrate.preflightHandle || !scan.preflight.complete;
        runBtn.textContent = migration.activity && migration.activity.kind === 'normal' ? '迁移中…' : '开始迁移';
        selectedLabel.textContent = '已选 ' + selected.size + ' 个文件夹';
        selectAll.checked = scan.folders.length > 0
          && selected.size === scan.folders.length;
        selectAll.indeterminate = selected.size > 0
          && selected.size < scan.folders.length;
        runBtn.classList.toggle('danger', state.migrate.mode === 'move');
      }
      normalSync = function () {
        listHost.querySelectorAll('input[type=checkbox]').forEach(function (check) { check.disabled = busy(); });
        updateButtons();
      };

      function draw() {
        if (!currentMigrate()) return;
        var rows = sortRows(scan.folders, columns, state.migrate);
        var head = h('tr', null, h('th', { style: 'width:36px' }, ''));
        columns.forEach(function (column) {
          var mark = state.migrate.order === column.key
            ? (state.migrate.asc ? ' ↑' : ' ↓') : '';
          head.appendChild(h('th', {
            class: 'sortable',
            onclick: function (event) {
              if (!currentMigrate() || !event.currentTarget.isConnected) return;
              cycleSort(state.migrate, column.key);
              draw();
            }
          }, column.label + mark));
        });
        var body = h('tbody');
        rows.forEach(function (item) {
          var check = h('input', {
            type: 'checkbox', checked: selected.has(item.folder), disabled: busy()
          });
          check.addEventListener('change', function () {
            if (!currentMigrate() || !check.isConnected || busy()) return;
            if (check.checked) selected.add(item.folder);
            else selected.delete(item.folder);
            conflictInvalidate(); updateButtons();
          });
          body.appendChild(h('tr', null,
            h('td', { style: 'padding:4px' }, check),
            h('td', { class: 'ellipsis', title: item.folder }, (item.date || item.folder) + (item.is_today ? '（今天）' : '')),
            h('td', { class: 'num' }, (item.stats_complete ? '' : '≥ ') + fmtNumber(item.files)),
            h('td', { class: 'num' }, (item.stats_complete ? '' : '≥ ') + fmtBytes(item.size))));
        });
        listHost.replaceChildren(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table', style: 'min-width:0;table-layout:fixed' }, h('thead', null, head), body)));
        updateButtons();
      }

      selectAll.addEventListener('change', function () {
        if (!currentMigrate() || !selectAll.isConnected || busy()) return;
        conflictInvalidate();
        selected.clear();
        if (selectAll.checked) {
          scan.folders.forEach(function (item) { selected.add(item.folder); });
        }
        draw();
      });
      rescan.addEventListener('click', function () {
        if (rescan.isConnected) refreshMigrate();
      });
      runBtn.addEventListener('click', function () {
        if (!currentMigrate() || !runBtn.isConnected || !selected.size || busy()
          || !migration.preflightHandle || !scan.preflight.complete) return;
        var modeText = state.migrate.mode === 'copy' ? '复制（保留源）' : '剪切（移动）';
        var folders = Array.from(selected);
        if (!window.confirm(
          '确认迁移\n\n操作模式: ' + modeText +
          '\n将迁移 ' + folders.length + ' 个日期文件夹到「' +
          (overview.target_dir || '目标目录') + '」。\n同名文件会跳过并计入重复，不会覆盖目标。\n\n确认继续？')) {
          return;
        }
        if (!currentMigrate() || !runBtn.isConnected || busy()) return;
        conflictInvalidate();
        var operation = { kind: 'normal', job: '' };
        migration.activity = operation;
        selected.clear(); draw(); syncLocks();
        var preflightHandle = state.migrate.preflightHandle;
        state.migrate.preflightHandle = '';
        post('/api/tools/migrate/run', {
          mode: state.migrate.mode, folders: folders, confirmed: true,
          preflight_handle: preflightHandle
        }).then(function (data) {
          if (migration.activity !== operation) return;
          if (!data || typeof data.job !== 'string' || !data.job) throw new Error('任务编号未能读取，请在任务页检查本次提交');
          operation.job = data.job;
          if (migration.refreshActivity) migration.refreshActivity();
        }).catch(function (error) {
          if (migration.activity !== operation) return;
          migration.activity = null;
          migration.lastMigrationJob = { status: 'error', error: error.message, result: { summary: '迁移提交失败：' + error.message } };
          if (migration.refreshActivity) migration.refreshActivity();
        });
      });
      draw(); syncLocks();
    }).catch(function (error) {
      if (!currentMigrate()) return;
      setError(host, new Error('读取迁移预检失败：结果不完整或暂时不可用，请刷新重试。'),
        function () { if (currentMigrate() && !busy()) renderMigrate(host); });
      host.appendChild(jobHost); host.appendChild(resultHost);
      showResults(); watchMigration(migration.activity);
    });

    function validatePreflight(scan) {
      function invalid() { throw new Error('迁移预检结果无效'); }
      function object(value) { return value && typeof value === 'object' && !Array.isArray(value); }
      function count(value) { return Number.isSafeInteger(value) && value >= 0; }
      function text(value, max, allowEmpty) { return typeof value === 'string' && value.length <= max && (allowEmpty || value.length > 0); }
      function stamp(value) { return value === null || typeof value === 'string' && /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(value); }
      if (!object(scan) || !Array.isArray(scan.folders) || scan.folders.length > 200
        || !Array.isArray(scan.conflicts) || scan.conflicts.length > 500 || !count(scan.total)
        || scan.total !== scan.folders.length || !object(scan.preflight)) invalid();
      var p = scan.preflight;
      if (p.version !== 1 || p.read_only !== true || p.observation_only !== true
        || ['complete', 'partial', 'blocked'].indexOf(p.status) < 0
        || !count(p.conflicts_total) || p.conflicts_total < scan.conflicts.length
        || !count(p.scanned_entries) || !count(p.skipped) || !stamp(p.observed_at) || p.observed_at === null
        || !text(p.source_label, 1024, true) || !text(p.target_label, 1024, true)
        || !Array.isArray(p.errors) || p.errors.length > 64
        || p.errors.some(function (code) { return !text(code, 100, false); })) invalid();
      ['complete', 'scan_complete', 'folders_complete', 'conflicts_complete', 'conflicts_total_is_lower_bound',
        'conflicts_truncated', 'limited', 'source_ready', 'target_ready'].forEach(function (key) { if (typeof p[key] !== 'boolean') invalid(); });
      if (p.complete !== (p.status === 'complete') || !p.scan_complete && !p.conflicts_total_is_lower_bound
        || p.conflicts_total > scan.conflicts.length && !p.conflicts_truncated
        || /[\\/]/.test(p.source_label + p.target_label)
        || p.complete && (p.limited || !p.scan_complete || !p.folders_complete
        || !p.conflicts_complete || p.conflicts_total_is_lower_bound || p.conflicts_truncated || p.errors.length || p.skipped
        || !p.source_ready || !p.target_ready || p.conflicts_total !== scan.conflicts.length)) invalid();
      if (p.complete && !text(p.handle, 128, false)) invalid();
      if (!p.complete && p.handle !== undefined) invalid();
      var folders = new Set(), keys = new Set();
      scan.folders.forEach(function (row) {
        if (!object(row) || !text(row.folder, 1024, false) || folders.has(row.folder)
          || !text(row.date, 64, true) || !count(row.files) || !count(row.size) || !count(row.conflicts)
          || typeof row.is_today !== 'boolean' || typeof row.stats_complete !== 'boolean'
          || typeof row.conflicts_complete !== 'boolean'
          || p.complete && (!row.stats_complete || !row.conflicts_complete)) invalid();
        folders.add(row.folder);
      });
      scan.conflicts.forEach(function (row) {
        if (!object(row) || !folders.has(row.folder) || !text(row.name, 32768, false) || row.content_checked !== false) invalid();
        var key = JSON.stringify([row.folder, row.name]);
        if (keys.has(key)) invalid();
        keys.add(key);
        ['source', 'target'].forEach(function (side) {
          var entry = row[side];
          if (!object(entry) || ['file', 'directory'].indexOf(entry.type) < 0
            || !(entry.size === null || count(entry.size)) || !stamp(entry.mtime)) invalid();
        });
      });
    }

    function drawPreflight(scan) {
      var p = scan.preflight;
      var reasons = { config_unavailable: '配置暂时不可读', config_invalid: '目录配置无效', unsafe_config_path: '配置路径无法安全核验',
        source_unavailable: '工作目录无法安全读取', target_unavailable: '目标目录无法安全读取', nested_roots: '源目录和目标目录相同或互相包含',
        native_unavailable: '当前环境缺少安全读取能力', unsafe_entry: '已跳过无法安全核验的项目', entry_unreadable_or_changed: '部分项目不可读或已变化',
        directory_changed: '目录在扫描期间发生变化', config_changed: '目录设置在扫描期间发生变化', time_budget: '已达到扫描时间预算',
        scan_entry_budget: '已达到累计项目预算', root_entry_budget: '已达到工作目录项目预算', folder_budget: '已达到日期目录预算',
        depth_budget: '已达到目录深度预算', conflict_detail_budget: '冲突明细已截断', response_size_budget: '已达到结果大小预算',
        target_branch_blocked: '目标同名文件阻断了子目录核验' };
      var labels = { complete: '预检已完成', partial: '预检部分完成', blocked: '预检已阻断' };
      var refresh = h('button', { class: 'btn', type: 'button', onclick: function (event) {
        if (event.currentTarget.isConnected) refreshMigrate();
      } }, '刷新预检');
      refreshButtons.push(refresh);
      var card = h('div', { id: 'migratePreflight', class: 'card', style: 'margin-bottom:12px;min-width:0', dataset: { migratePreflight: '' } },
        h('div', { class: 'toolbar', style: 'flex-wrap:wrap' }, h('span', { class: 'row-title' }, '同名冲突预检'), h('span', { class: 'spacer' }), refresh),
        h('div', { id: 'migratePreflightState', role: 'status', 'aria-live': 'polite', style: 'margin-top:8px;overflow-wrap:anywhere', dataset: { status: p.status } },
          labels[p.status] + ' · 发现' + (p.conflicts_total_is_lower_bound ? '至少 ' : ' ') + fmtNumber(p.conflicts_total)
          + ' 条冲突 · 已返回 ' + fmtNumber(scan.conflicts.length) + ' 条' + (p.conflicts_truncated ? '（明细截断）' : '')),
        h('div', { class: 'muted small', style: 'margin-top:8px;overflow-wrap:anywhere' },
          '源：' + (p.source_label || '未就绪') + ' · 目标：' + (p.target_label || '未就绪') + ' · 观察时间：' + p.observed_at),
        h('div', { class: 'muted small', style: 'margin-top:8px' },
          '预检仅核对同路径项目，尚未比较内容。只有两端都是文件的冲突可勾选，最多 100 项；目录冲突仅供查看。执行前必须重新预览并核验内容。'));
      if (p.errors.length) card.appendChild(h('div', { class: 'small', style: 'margin-top:8px;overflow-wrap:anywhere' },
        Array.from(new Set(p.errors.map(function (code) { return reasons[code] || '部分内容未能安全核验'; }))).join('；') + '。请检查后刷新。'));
      if (!p.complete) card.appendChild(h('div', { class: 'small', style: 'margin-top:8px' },
        '预检不完整，冲突数量和目录统计可能仅为已读取下限；未返回的项目未作判断。'));
      var conflictsHost = h('div', { dataset: { migrateConflicts: '' }, style: 'margin-top:12px;min-width:0' });
      card.appendChild(conflictsHost); host.appendChild(card);
      if (!scan.conflicts.length) {
        conflictsHost.appendChild(empty(p.complete ? '本次未发现同路径冲突；文件内容未比较。'
          : p.status === 'blocked' ? '预检已阻断，请检查目录设置或运行环境后刷新。'
            : '本次尚无可显示的冲突明细，不能据此判断没有冲突。请检查扫描提示后刷新。'));
        return;
      }
      var selection = new Set(), order = { order: '', asc: true }, weights = [0.6, 2.8, 2.6, 2.6];
      var page = 1, tableVersion = 0, previewSequence = 0, plan = null;
      var records = scan.conflicts.map(function (row) {
        return { key: JSON.stringify([row.folder, row.name]), path: row.folder + (row.name === '.' ? '' : '/' + row.name),
          folder: row.folder, name: row.name, executable: p.status !== 'blocked' && p.source_ready && p.target_ready && row.source.type === 'file' && row.target.type === 'file',
          source_type: row.source.type === 'file' ? '文件' : '目录', target_type: row.target.type === 'file' ? '文件' : '目录',
          source_size: row.source.size, target_size: row.target.size, source_mtime: row.source.mtime, target_mtime: row.target.mtime };
      });
      var compare = h('select', { id: 'migrateConflictCompare', class: 'input', 'aria-label': '冲突对比列', style: 'width:auto;min-width:100px' },
        h('option', { value: 'size' }, '大小'), h('option', { value: 'type' }, '类型'), h('option', { value: 'mtime' }, '修改时间'));
      var filter = h('input', { id: 'migrateConflictsFilter', class: 'input', type: 'search', placeholder: '筛选已返回的相对路径',
        'aria-label': '筛选已返回的冲突', style: 'min-width:0;max-width:100%;flex:1' });
      var selectionLabel = h('span', { class: 'muted small', 'aria-live': 'polite' });
      var tableHost = h('div', { style: 'min-width:0' });
      var action = h('select', { id: 'migrateConflictAction', class: 'input', 'aria-label': '冲突操作', style: 'width:auto;min-width:120px;max-width:100%' },
        h('option', { value: 'overwrite' }, '覆盖目标文件'), h('option', { value: 'delete_local' }, '删除源文件（可恢复）'));
      var mode = h('select', { id: 'migrateConflictMode', class: 'input', 'aria-label': '覆盖模式', style: 'width:auto;min-width:120px;max-width:100%' },
        h('option', { value: 'copy' }, '复制（保留源）'), h('option', { value: 'move' }, '剪切（目标核验后备份源）'));
      var modeLabel = h('label', { for: 'migrateConflictMode', class: 'small' }, '覆盖模式');
      var previewButton = h('button', { id: 'migrateConflictPreview', class: 'btn primary', type: 'button' }, '预览所选冲突');
      var executeButton = h('button', { id: 'migrateConflictExecute', class: 'btn danger', type: 'button', disabled: true }, '确认执行…');
      var planStatus = h('div', { id: 'migrateConflictStatus', role: 'status', 'aria-live': 'polite', class: 'small',
        style: 'margin-top:8px;overflow-wrap:anywhere' });
      var planHost = h('div', { id: 'migrateConflictPlan', style: 'min-width:0;margin-top:8px' });
      conflictsHost.appendChild(h('div', { class: 'toolbar', style: 'flex-wrap:wrap;margin-bottom:8px' },
        h('label', { for: 'migrateConflictsFilter', class: 'small' }, '相对路径'), filter, selectionLabel));
      conflictsHost.appendChild(h('div', { class: 'toolbar', style: 'flex-wrap:wrap;margin-bottom:8px' },
        h('label', { for: 'migrateConflictCompare', class: 'small' }, '对比列'), compare));
      conflictsHost.appendChild(tableHost);
      conflictsHost.appendChild(h('div', { class: 'toolbar', style: 'flex-wrap:wrap;margin-top:12px' },
        h('label', { for: 'migrateConflictAction', class: 'small' }, '冲突操作'), action, modeLabel, mode));
      conflictsHost.appendChild(h('div', { class: 'small', style: 'margin-top:8px;overflow-wrap:anywhere' },
        '覆盖前先保留旧目标的恢复备份；剪切仅在新目标写入并完整核验后，才把源文件移入恢复备份。删除源文件也只移入恢复备份，不永久删除；即使两端内容不同仍可选择删除源文件。'));
      conflictsHost.appendChild(h('div', { class: 'toolbar', style: 'flex-wrap:wrap;margin-top:8px' },
        h('span', { class: 'spacer' }), previewButton, executeButton));
      conflictsHost.appendChild(planStatus); conflictsHost.appendChild(planHost);
      function signature() { return JSON.stringify([action.value, action.value === 'overwrite' ? mode.value : 'copy', Array.from(selection).sort()]); }
      function livePlan() { return plan && plan.signature === signature() && Date.now() < plan.expiresAt; }
      function invalidate(message) {
        previewSequence++; plan = null; planHost.replaceChildren();
        planStatus.textContent = message || ''; conflictSync();
      }
      conflictInvalidate = function () { invalidate('选择或模式已变化，请重新预览冲突。'); };
      conflictSync = function () {
        if (!currentMigrate()) return;
        var locked = busy(), deleting = action.value === 'delete_local';
        action.disabled = locked; mode.disabled = locked || deleting;
        modeLabel.classList.toggle('muted', deleting);
        filter.disabled = locked; compare.disabled = locked;
        previewButton.disabled = locked || selection.size < 1 || selection.size > 100;
        previewButton.textContent = migration.activity && migration.activity.kind === 'preview' ? '核验内容中…' : '预览所选冲突';
        executeButton.disabled = locked || !livePlan();
        tableHost.querySelectorAll('input[data-conflict-key]').forEach(function (check) {
          check.disabled = locked || check.dataset.executable !== 'true' || selection.size >= 100 && !selection.has(check.dataset.conflictKey);
        });
        var all = tableHost.querySelector('#migrateConflictSelect');
        if (all) all.disabled = locked || all.dataset.empty === 'true';
      };
      action.addEventListener('change', function () {
        if (!currentMigrate() || !action.isConnected || busy()) return;
        invalidate('操作已变化，请重新预览冲突。');
      });
      mode.addEventListener('change', function () {
        if (!currentMigrate() || !mode.isConnected || busy()) return;
        invalidate('覆盖模式已变化，请重新预览冲突。');
      });
      previewButton.addEventListener('click', function () {
        if (!currentMigrate() || !previewButton.isConnected || busy() || !selection.size || selection.size > 100) return;
        var selectedRows = records.filter(function (row) { return selection.has(row.key); });
        if (selectedRows.length !== selection.size || selectedRows.some(function (row) { return !row.executable; })) return;
        invalidate();
        var sequence = previewSequence, binding = signature();
        var operation = { kind: 'preview' }; migration.activity = operation; syncLocks();
        planStatus.textContent = '正在核验所选文件的两端内容…';
        var payload = { action: action.value, mode: action.value === 'overwrite' ? mode.value : 'copy',
          items: selectedRows.map(function (row) { return { folder: row.folder, name: row.name }; }) };
        post('/api/tools/migrate/conflicts/preview', payload).then(function (data) {
          if (!currentMigrate() || sequence !== previewSequence || binding !== signature() || migration.activity !== operation) return;
          validatePlan(data, payload, selectedRows);
          plan = { data: data, signature: binding, expiresAt: Date.now() + data.expires_in * 1000 };
          drawPlan(data);
          planStatus.textContent = '预览已核验 ' + data.count + ' 个文件，有效期 ' + data.expires_in + ' 秒；执行前将再次核验。';
          setTimeout(function () {
            if (currentMigrate() && plan && plan.data === data && Date.now() >= plan.expiresAt) invalidate('冲突预览已过期，请重新预览。');
          }, data.expires_in * 1000 + 20);
        }).catch(function (error) {
          if (currentMigrate() && sequence === previewSequence && migration.activity === operation) {
            plan = null; planHost.replaceChildren(); planStatus.textContent = '冲突预览失败：' + error.message + '。请检查后重试预览。';
          }
        }).finally(function () {
          if (migration.activity === operation) migration.activity = null;
          if (migration.refreshActivity) migration.refreshActivity();
        });
      });
      executeButton.addEventListener('click', function () {
        if (!currentMigrate() || !executeButton.isConnected || busy() || !livePlan()) return;
        var chosen = plan, operation = { kind: 'confirm' }; migration.activity = operation; syncLocks();
        confirmPlan(chosen.data).then(function (confirmed) {
          if (migration.activity !== operation) return;
          migration.activity = null;
          if (!currentMigrate()) return;
          if (!confirmed) { syncLocks(); executeButton.focus(); return; }
          if (plan !== chosen || !livePlan()) { invalidate('确认期间预览已失效，请重新预览。'); syncLocks(); return; }
          var id = chosen.data.plan_id;
          operation.kind = 'conflict'; operation.job = ''; migration.activity = operation;
          selection.clear(); invalidate('本次计划已提交；再次操作前请刷新预检并重新预览。');
          migration.preflightHandle = ''; draw(); syncLocks();
          post('/api/tools/migrate/conflicts/execute', { plan_id: id, confirmed: true }).then(function (data) {
            if (migration.activity !== operation) return;
            if (!data || typeof data.job !== 'string' || !data.job) throw new Error('任务编号未能读取，请在任务页检查本次提交');
            operation.job = data.job;
            if (migration.refreshActivity) migration.refreshActivity();
          }).catch(function (error) {
            if (migration.activity !== operation) return;
            migration.activity = null;
            migration.lastConflictJob = { status: 'error', error: error.message, result: { summary: '冲突处理提交失败：' + error.message } };
            if (migration.refreshActivity) migration.refreshActivity();
          });
        });
      });
      filter.addEventListener('input', function () { if (currentMigrate() && filter.isConnected) { page = 1; draw(); } });
      compare.addEventListener('change', function () {
        if (!currentMigrate() || !compare.isConnected) return;
        order.order = ''; order.asc = true; page = 1; weights = [0.6, 2.8, 2.6, 2.6]; draw();
      });
      function validatePlan(data, requested, selectedRows) {
        function fail() { throw new Error('服务端预览不完整或与选择不一致'); }
        function count(value) { return Number.isSafeInteger(value) && value >= 0; }
        function label(value) { return typeof value === 'string' && value.length > 0 && value.length <= 1024
          && value.indexOf('/') < 0 && value.indexOf(String.fromCharCode(92)) < 0
          && Array.from(value).every(function (ch) { var code = ch.charCodeAt(0); return code > 31 && code !== 127; }); }
        if (!data || typeof data !== 'object' || !/^[0-9a-f]{64}$/.test(data.plan_id || '')
          || data.action !== requested.action || data.mode !== requested.mode
          || data.count !== selectedRows.length || data.count < 1 || data.count > 100
          || !count(data.total_bytes) || !count(data.different) || data.different > data.count
          || !Number.isSafeInteger(data.expires_in) || data.expires_in < 1 || data.expires_in > 300
          || !label(data.source_label) || !label(data.target_label)
          || typeof data.note !== 'string' || !data.note || data.note.length > 8192
          || !Array.isArray(data.items) || data.items.length !== data.count) fail();
        var expected = new Set(selectedRows.map(function (row) { return row.path; })), size = 0, different = 0;
        data.items.forEach(function (row) {
          if (!row || !expected.has(row.path) || !count(row.source_bytes) || !count(row.target_bytes) || typeof row.identical !== 'boolean') fail();
          expected.delete(row.path); size += row.source_bytes + row.target_bytes; if (!row.identical) different++;
        });
        if (expected.size || size !== data.total_bytes || different !== data.different) fail();
      }
      function planAction(data) {
        return data.action === 'delete_local' ? '删除源文件（移入恢复备份）'
          : data.mode === 'move' ? '覆盖目标并剪切源文件' : '复制并覆盖目标文件';
      }
      function planWarnings(data) {
        return data.action === 'delete_local'
          ? '将把源目录中的所选文件移入同目录恢复备份，目标文件保持原状；不永久删除。'
          : '覆盖前保留旧目标的恢复备份。' + (data.mode === 'move'
            ? '新目标完整核验通过后，才把源文件移入恢复备份；不永久删除。' : '源文件保留。');
      }
      function drawPlan(data) {
        var rows = data.items.map(function (row) {
          return { path: row.path, source: row.source_bytes, target: row.target_bytes,
            comparison: row.identical ? '内容相同' : '内容不同' };
        });
        planHost.replaceChildren(h('div', { class: 'small', style: 'overflow-wrap:anywhere;margin-bottom:8px' },
          planAction(data) + ' · 源：' + data.source_label + ' · 目标：' + data.target_label
          + ' · 两端合计 ' + fmtBytes(data.total_bytes) + ' · 相同 ' + (data.count - data.different) + ' 项 / 不同 ' + data.different + ' 项'));
        if (data.action === 'delete_local' && data.different) planHost.appendChild(h('div', { class: 'error small', role: 'alert',
          style: 'padding:12px;margin-bottom:8px;overflow-wrap:anywhere' },
          '注意：' + data.different + ' 个源文件与目标内容不同，删除源文件会把这些不同内容移入恢复备份。目标文件不会因此补全。'));
        planHost.appendChild(h('div', { class: 'small', style: 'margin-bottom:8px;overflow-wrap:anywhere' }, data.note));
        drawResultTable(planHost, rows, [
          { key: 'path', label: '相对路径' }, { key: 'source', label: '源大小', bytes: true },
          { key: 'target', label: '目标大小', bytes: true }, { key: 'comparison', label: '内容核验' }], '冲突操作预览');
      }
      function confirmPlan(data) {
        return new Promise(function (resolve) {
          var overlay = h('div', { class: 'preview-overlay', role: 'dialog', 'aria-modal': 'true', 'aria-label': '确认冲突处理' });
          var box = h('div', { class: 'preview-box', style: 'width:720px;max-width:100%;min-width:0' });
          var body = h('div', { style: 'padding:12px;overflow:auto;min-height:0;overflow-wrap:anywhere' },
            h('div', { class: 'row-title' }, planAction(data)),
            h('div', { style: 'margin-top:8px' }, '源：' + data.source_label + ' · 目标：' + data.target_label),
            h('div', { style: 'margin-top:8px' }, '共 ' + data.count + ' 个文件，两端合计 ' + fmtBytes(data.total_bytes)
              + '；内容不同 ' + data.different + ' 项。'),
            h('div', { style: 'margin-top:8px' }, planWarnings(data)),
            h('div', { class: 'small', style: 'margin-top:8px' }, data.note));
          if (data.action === 'delete_local' && data.different) body.appendChild(h('div', { class: 'error small', role: 'alert',
            style: 'padding:12px;margin-top:8px' }, '注意：内容不同的 ' + data.different + ' 个源文件也将移入恢复备份，目标不会补全。'));
          var details = h('ul', { class: 'small', style: 'padding-left:20px;margin-top:12px' });
          data.items.forEach(function (row) { details.appendChild(h('li', null, row.path + ' · ' + (row.identical ? '内容相同' : '内容不同'))); });
          body.appendChild(details);
          var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
          var accept = h('button', { class: 'btn danger', type: 'button' }, data.action === 'delete_local' ? '移入恢复备份' : '确认覆盖');
          var closed = false, observer;
          function close(value) {
            if (closed) return; closed = true; if (observer) observer.disconnect(); overlay.remove();
            if (currentMigrate() && executeButton.isConnected) executeButton.focus(); resolve(value);
          }
          cancel.addEventListener('click', function () { close(false); });
          accept.addEventListener('click', function (event) { if (currentMigrate() && event.currentTarget.isConnected) close(true); });
          overlay.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' || event.key === 'Enter') { event.preventDefault(); event.stopPropagation(); if (event.key === 'Escape') close(false); }
            if (event.key === 'Tab') { event.preventDefault(); (document.activeElement === cancel ? accept : cancel).focus(); }
          });
          box.appendChild(h('div', { class: 'preview-caption' }, '确认冲突处理')); box.appendChild(body);
          box.appendChild(h('div', { class: 'toolbar', style: 'padding:12px;flex-wrap:wrap;justify-content:flex-end;flex-shrink:0' }, cancel, accept));
          overlay.appendChild(box); host.appendChild(overlay); cancel.focus();
          observer = new MutationObserver(function () { if (!currentMigrate() || !overlay.isConnected) close(false); });
          observer.observe(host, { childList: true });
        });
      }
      function draw(focusKey) {
        if (!currentMigrate() || !tableHost.isConnected) return;
        var version = ++tableVersion;
        function active(event) { return currentMigrate() && version === tableVersion && (!event || event.currentTarget.isConnected); }
        var field = ['size', 'type', 'mtime'].indexOf(compare.value) >= 0 ? compare.value : 'size';
        var fieldLabel = { size: '大小', type: '类型', mtime: '修改' }[field];
        var columns = [{ key: 'select', label: '' }, { key: 'path', label: '相对路径' },
          { key: 'source_' + field, label: '源' + fieldLabel }, { key: 'target_' + field, label: '目标' + fieldLabel }];
        var query = filter.value.trim().toLocaleLowerCase();
        var filtered = records.filter(function (row) { return !query || row.path.toLocaleLowerCase().indexOf(query) >= 0; });
        selectionLabel.textContent = '已选 ' + selection.size + ' / 100 个文件';
        if (!filtered.length) { tableHost.replaceChildren(empty('当前筛选无结果（已返回 ' + records.length + ' 条），清空筛选可查看全部。')); return; }
        var sorted = sortRows(filtered, columns, order), pages = Math.max(1, Math.ceil(sorted.length / 200));
        page = Math.min(page, pages);
        var eligible = filtered.filter(function (row) { return row.executable; });
        var chosen = eligible.filter(function (row) { return selection.has(row.key); }).length;
        var select = h('input', { id: 'migrateConflictSelect', type: 'checkbox', checked: eligible.length > 0 && chosen === eligible.length,
          disabled: busy() || !eligible.length, dataset: { empty: String(!eligible.length) },
          'aria-label': '选择筛选结果中的文件冲突（最多 100 项）' });
        select.indeterminate = chosen > 0 && chosen < eligible.length;
        select.addEventListener('change', function (event) {
          if (!active(event) || busy()) return;
          var proposed = new Set(selection);
          eligible.forEach(function (row) { if (select.checked) proposed.add(row.key); else proposed.delete(row.key); });
          if (proposed.size > 100) { planStatus.textContent = '一次最多选择 100 个文件，请先筛选或逐项选择。'; draw(); return; }
          selection = proposed; invalidate('选择已变化，请重新预览冲突。'); draw();
        });
        var head = h('tr', null, h('th', { style: 'padding:4px' }, select)), focusButton;
        columns.slice(1).forEach(function (column) {
          var selected = order.order === column.key;
          var button = h('button', { class: 'btn ghost mini', type: 'button', title: column.label,
            style: 'max-width:100%;padding:3px 0;white-space:normal', onclick: function (event) {
              if (active(event)) { cycleSort(order, column.key); page = 1; draw(column.key); }
            } }, column.label + (selected ? order.asc ? ' ↑' : ' ↓' : ''));
          if (column.key === focusKey) focusButton = button;
          head.appendChild(h('th', { 'aria-sort': selected ? order.asc ? 'ascending' : 'descending' : 'none' }, button));
        });
        var body = h('tbody', { id: 'migrateConflictsBody' });
        sorted.slice((page - 1) * 200, page * 200).forEach(function (row) {
          var check = h('input', { type: 'checkbox', checked: selection.has(row.key), disabled: busy() || !row.executable || selection.size >= 100 && !selection.has(row.key),
            title: row.executable ? '选择文件冲突' : p.status === 'blocked' ? '预检已阻断，请检查后刷新' : '目录冲突仅供查看，不能覆盖或删除',
            dataset: { conflictKey: row.key, executable: String(row.executable) }, 'aria-label': '选择冲突 ' + row.path });
          check.addEventListener('change', function (event) {
            if (!active(event) || busy() || !row.executable) return;
            if (check.checked && selection.size < 100) selection.add(row.key); else selection.delete(row.key);
            invalidate('选择已变化，请重新预览冲突。'); draw();
          });
          var tr = h('tr', null, h('td', { style: 'padding:4px' }, check));
          columns.slice(1).forEach(function (column) {
            if (column.key === 'path') { tr.appendChild(h('td', { class: 'ellipsis', title: row.path }, row.path)); return; }
            var side = column.key.indexOf('source_') === 0 ? 'source' : 'target';
            var summary = row[side + '_type'] + ' · ' + (row[side + '_size'] === null ? '—' : fmtBytes(row[side + '_size']));
            var stamp = row[side + '_mtime'] || '—';
            tr.appendChild(h('td', { title: summary + ' · ' + stamp },
              h('div', { class: 'ellipsis' }, field === 'mtime' ? stamp : summary),
              h('div', { class: 'muted small ellipsis' }, field === 'mtime' ? summary : stamp)));
          }); body.appendChild(tr);
        });
        var table = h('table', { class: 'db-table', 'aria-label': '同名冲突预检', style: 'min-width:0;table-layout:fixed' }, h('thead', null, head), body);
        var wrap = h('div', { class: 'table-wrap', style: 'min-width:0' }, table);
        var footer = h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' },
          h('span', { class: 'muted small' }, '第 ' + page + ' / ' + pages + ' 页 · 共 ' + filtered.length + ' 条（已返回 ' + records.length + ' 条）'),
          h('span', { class: 'spacer' }));
        if (pages > 1) [['首页', 1, page === 1], ['上一页', page - 1, page === 1], ['下一页', page + 1, page === pages], ['末页', pages, page === pages]].forEach(function (item) {
          footer.appendChild(h('button', { class: 'btn mini', type: 'button', disabled: item[2], onclick: function (event) {
            if (active(event)) { page = item[1]; draw(); }
          } }, item[0]));
        });
        tableHost.replaceChildren(wrap, footer);
        weights = weights.slice(); columnTools(table, footer, columns, records, weights, { menuHost: wrap });
        if (focusButton) focusButton.focus();
        conflictSync();
      }
      draw();
    }

    function drawResultTable(container, records, columns, label) {
      var order = { order: '', asc: true }, weights = columns.map(function (column) {
        return column.key === 'path' ? 2 : column.key === 'detail' ? 3 : column.key === 'comparison' ? 1.5 : 1;
      });
      var tableHost = h('div', { style: 'min-width:0' }); container.appendChild(tableHost);
      function draw(focusKey) {
        if (!currentMigrate() || !tableHost.isConnected) return;
        var head = h('tr'), focusButton;
        columns.forEach(function (column) {
          var sorted = order.order === column.key;
          var button = h('button', { class: 'btn ghost mini', type: 'button',
            style: 'max-width:100%;padding:3px 0;white-space:normal', onclick: function (event) {
              if (currentMigrate() && event.currentTarget.isConnected) { cycleSort(order, column.key); draw(column.key); }
            } }, column.label + (sorted ? order.asc ? ' ↑' : ' ↓' : ''));
          if (column.key === focusKey) focusButton = button;
          head.appendChild(h('th', { 'aria-sort': sorted ? order.asc ? 'ascending' : 'descending' : 'none' }, button));
        });
        var body = h('tbody');
        sortRows(records, columns, order).forEach(function (row) {
          var tr = h('tr'); columns.forEach(function (column) {
            var text = row[column.key] == null ? '—' : column.bytes ? fmtBytes(row[column.key]) : String(row[column.key]);
            tr.appendChild(h('td', { class: column.key === 'detail' ? 'small' : 'ellipsis', title: text,
              style: column.key === 'detail' ? 'white-space:pre-wrap;overflow-wrap:anywhere' : '' }, text));
          }); body.appendChild(tr);
        });
        var table = h('table', { class: 'db-table', 'aria-label': label, style: 'min-width:0;table-layout:fixed' }, h('thead', null, head), body);
        var wrap = h('div', { class: 'table-wrap', style: 'min-width:0' }, table);
        var footer = h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' },
          h('span', { class: 'muted small' }, '共 ' + records.length + ' 项'), h('span', { class: 'spacer' }));
        tableHost.replaceChildren(wrap, footer); columnTools(table, footer, columns, records, weights, { menuHost: wrap });
        if (focusButton) focusButton.focus();
      }
      draw();
    }
    function showResults() {
      if (!currentMigrate() || !resultHost.isConnected) return;
      resultHost.replaceChildren();
      [['normal', migration.lastMigrationJob], ['conflict', migration.lastConflictJob]].forEach(function (entry) {
        var job = entry[1]; if (!job) return;
        var conflict = entry[0] === 'conflict', result = job.result || {};
        var failed = job.status === 'error' || result.failed > 0 || result.partial || result.error;
        var status = job.status === 'cancelled' || result.cancelled ? '已取消' : failed ? '失败' : '已完成';
        if (result.partial) status += '（部分完成，需核对恢复回执）';
        var card = h('div', { class: 'card', dataset: { migrateResult: entry[0] }, style: 'margin-top:12px;min-width:0' },
          h('div', { class: 'row-title', style: 'overflow-wrap:anywhere' }, (conflict ? '冲突处理' : '普通迁移') + ' · ' + status),
          h('div', { class: 'small', style: 'margin-top:8px;overflow-wrap:anywhere' }, result.summary || job.error || '请核对下方结果'));
        resultHost.appendChild(card);
        if (result.error || job.error) card.appendChild(h('div', { class: 'small', style: 'color:var(--danger);margin-top:8px;overflow-wrap:anywhere' },
          result.error || job.error));
        if (conflict) card.appendChild(h('div', { class: 'small', style: 'margin:8px 0;overflow-wrap:anywhere' },
          '已完成 ' + fmtNumber(result.ok || 0) + ' / ' + fmtNumber(result.total || 0) + ' 项 · 失败 ' + fmtNumber(result.failed || 0)
          + ' 项 · 未执行 ' + fmtNumber(result.unprocessed || 0) + ' 项。恢复回执在本页面会话中保留，刷新预检不会清除；文件留在回执所示源或目标目录。'));
        var rows = Array.isArray(result.results) ? result.results : [];
        if (rows.length) drawResultTable(card, rows.map(function (row) {
          return { path: conflict ? row.path : row.folder, status: row.ok ? '已完成' : job.status === 'cancelled' || result.cancelled ? '已取消，未完成' : '失败',
            detail: conflict ? row.error || (row.ok ? '请核对恢复回执' : '本项未完整完成，请核对原目录与恢复备份')
              : '迁移 ' + fmtNumber(row.moved || 0) + ' 个 · 重复跳过 ' + fmtNumber(row.duplicates || 0) + ' 个' + (row.error ? '\n' + row.error : '') };
        }), [{ key: 'path', label: conflict ? '相对路径' : '文件夹' }, { key: 'status', label: '结果' }, { key: 'detail', label: '明细' }], conflict ? '冲突处理结果' : '普通迁移结果');
        var receipts = Array.isArray(result.receipts) ? result.receipts : [];
        if (receipts.length) {
          card.appendChild(h('div', { class: 'row-title', style: 'margin-top:12px;margin-bottom:8px' }, '恢复回执'));
          drawResultTable(card, receipts.map(function (receipt) {
            var flags = [['published', '目标已发布'], ['removed', '原文件已移入备份'], ['restored', '原文件已还原']];
            var states = flags.filter(function (item) { return typeof receipt[item[0]] === 'boolean'; })
              .map(function (item) { return item[1] + '：' + (receipt[item[0]] ? '是' : '否'); });
            states.push('完整核验：' + (receipt.verified === true ? '已通过' : '未通过'));
            states.push('状态不确定：' + (receipt.state_uncertain === true ? '是，请人工核对' : '未报告'));
            return { path: (receipt.side === 'source' ? '源目录' : receipt.side === 'target' ? '目标目录' : '待核对') + ' · ' + receipt.path,
              detail: '恢复备份：' + (receipt.backup || '未取得安全备份路径，请核对原目录') + '\n' + states.join('\n') };
          }), [{ key: 'path', label: '所在端与路径' }, { key: 'detail', label: '备份与核验' }], '冲突恢复回执');
        } else if (conflict) card.appendChild(h('div', { class: 'small', style: 'margin-top:8px' },
          '本次尚无恢复回执。若任务提交或状态读取失败，请先在任务页核对结果，再重新预览。'));
      });
    }
  }

  function renderModule(host, key) {
    host.replaceChildren();
    setLoading(host, '正在读取模块信息…');
    api('/api/modules/' + encodeURIComponent(key)).then(function (data) {
      host.replaceChildren();
      host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title' }, data.name),
        h('div', { class: 'muted small', style: 'margin-top:4px' }, data.desc || ''),
        h('div', { class: 'muted small', style: 'margin-top:6px' }, data.note || '')));

      var settings = data.settings || [];
      if (settings.length) {
        var card = h('div', { class: 'card', style: 'margin-bottom:12px' });
        card.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '当前配置'));
        settings.forEach(function (item) {
          card.appendChild(h('div', { class: 'kv' },
            h('span', { class: 'muted' }, item.label),
            h('span', null, item.value || '-')));
        });
        host.appendChild(card);
      }

      var actions = data.actions || [];
      if (actions.length) {
        var actionCard = h('div', { class: 'card' });
        actionCard.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '桌面操作'));
        actions.forEach(function (name) {
          actionCard.appendChild(h('button', {
            class: 'btn', type: 'button', disabled: true,
            title: '该操作暂未在 Web 端开放，请在桌面端使用',
            style: 'margin:4px'
          }, name));
        });
        actionCard.appendChild(h('div', { class: 'muted small', style: 'margin-top:8px' },
          '入口已预留；当前版本只提供只读概览。'));
        host.appendChild(actionCard);
      }

      if (data.days && data.days.length) {
        var daysCard = h('div', { class: 'card', style: 'margin-top:12px' });
        daysCard.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '最近日期'));
        var days = h('div', { class: 'days' });
        data.days.forEach(function (day) {
          days.appendChild(h('span', { class: 'badge' }, day));
        });
        daysCard.appendChild(days);
        host.appendChild(daysCard);
      }
    }).catch(function (error) {
      setError(host, error, function () { renderModule(host, key); });
    });
  }

  function mountTaskDeletion(host, data, current) {
    var taskState = state.tasks;
    if (!taskState.selected) taskState.selected = new Set();
    var selected = taskState.selected, checks = [], controls = [], activity = taskState.activity;
    var available = new Set((data.tasks || []).map(function (row) { return row.id; }));
    Array.from(selected).forEach(function (id) { if (!available.has(id)) selected.delete(id); });
    var section = h('div', { class: 'card', style: 'margin-bottom:12px' });
    var status = h('div', { class: 'small', role: 'status', style: 'margin-top:8px;overflow-wrap:anywhere' });
    var receiptHost = h('div', { style: 'margin-top:12px;min-width:0' });
    var progressHost = h('div', { style: 'margin-top:12px' });
    var count = h('span', { class: 'small' });
    var removeSelected = h('button', { class: 'btn danger', type: 'button' }, '删除所选任务');
    var removeAll = h('button', { class: 'btn danger', type: 'button' }, '全部删除');
    var refresh = h('button', { class: 'btn', type: 'button', onclick: function () { if (!busy()) renderTasks(host); } }, '刷新任务状态');
    var all = h('input', { type: 'checkbox', 'aria-label': '选择全部任务组' });
    section.appendChild(h('div', { class: 'toolbar', style: 'flex-wrap:wrap' }, count, removeSelected, removeAll, refresh));
    section.appendChild(status); section.appendChild(progressHost); section.appendChild(receiptHost); host.appendChild(section);
    taskState.needsRefresh = false;
    var complete = data.complete === true && data.config_readable === true && data.query_state !== 'unknown';
    status.textContent = complete ? (data.query_state === 'empty' ? '已完整查询：当前没有已安装的计划任务。' : '已完整查询计划任务。')
      : (data.error || '任务状态无法完整核实') + '；未知状态不会当作未安装，删除已禁用。';
    function busy() { return !!taskState.activity || !!state.tasks.testing; }
    function sync() {
      if (!current()) { if (taskState.deletionView && taskState.deletionView.sync !== sync) taskState.deletionView.sync(); return; }
      var locked = busy();
      if (taskState.deletionError) status.textContent = taskState.deletionError;
      count.textContent = '已选 ' + selected.size + ' 组 · 原生任务 ' + (data.native_tasks || []).length + ' 项';
      all.checked = available.size > 0 && selected.size === available.size;
      all.indeterminate = selected.size > 0 && selected.size < available.size;
      all.disabled = locked || !complete || !available.size;
      checks.forEach(function (entry) { entry.input.checked = selected.has(entry.id); entry.input.disabled = locked || !complete; });
      controls.forEach(function (button) { button.disabled = locked; });
      removeSelected.disabled = locked || !complete || taskState.needsRefresh || !selected.size;
      removeAll.disabled = locked || !complete || taskState.needsRefresh; refresh.disabled = locked;
    }
    all.addEventListener('change', function () {
      if (busy() || !complete || !current()) return;
      available.forEach(function (id) { if (all.checked) selected.add(id); else selected.delete(id); }); sync();
    });
    function rowCheckbox(item) {
      var input = h('input', { type: 'checkbox', 'aria-label': '选择任务 ' + item.label });
      checks.push({ input: input, id: item.id });
      input.addEventListener('change', function () {
        if (busy() || !complete || !current()) return;
        if (input.checked) selected.add(item.id); else selected.delete(item.id); sync();
      });
      sync(); return input;
    }
    function receipts(job) {
      receiptHost.replaceChildren();
      if (!job) return;
      var result = job.result || {}, labels = { deleted: '已删除并核对', already_absent: '原本不存在', failed: '删除失败', uncertain: '结果不明', unprocessed: '未执行' };
      receiptHost.appendChild(h('div', { class: 'row-title' }, '本次删除回执'));
      receiptHost.appendChild(h('div', { class: 'small', style: 'margin-top:6px;overflow-wrap:anywhere' },
        '已删除 ' + fmtNumber(result.deleted) + ' · 原本不存在 ' + fmtNumber(result.already_absent) + ' · 失败 ' + fmtNumber(result.failed)
        + ' · 结果不明 ' + fmtNumber(result.uncertain) + ' · 未执行 ' + fmtNumber(result.unprocessed)));
      if (job.error || result.error) receiptHost.appendChild(h('div', { class: 'error small', style: 'margin-top:8px' }, result.error || job.error));
      var table = h('table', { class: 'db-table task-receipt-table task-readable-table', style: 'min-width:0;table-layout:fixed;width:100%' });
      table.appendChild(h('thead', null, h('tr', null, h('th', null, '原生任务'), h('th', null, '删除前'), h('th', null, '写后核对'), h('th', null, '结果'))));
      var body = h('tbody');
      (result.receipts || []).forEach(function (row) {
        body.appendChild(h('tr', null, h('td', { 'data-label': '原生任务', style: 'overflow-wrap:anywhere' }, row.name),
          h('td', { 'data-label': '删除前' }, row.before === 'present' ? '存在' : row.before === 'absent' ? '不存在' : '未知'),
          h('td', { 'data-label': '写后核对' }, row.after === 'present' ? '仍存在' : row.after === 'absent' ? '不存在' : '未知'),
          h('td', { 'data-label': '结果', style: 'overflow-wrap:anywhere' }, labels[row.state] || '未核实')));
      });
      table.appendChild(body);
      if ((result.receipts || []).length) {
        var widths = h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' });
        receiptHost.appendChild(h('div', { class: 'table-wrap' }, table)); receiptHost.appendChild(widths);
        columnTools(table, widths, [{ key: 'name', label: '原生任务' }, { key: 'before', label: '删除前' },
          { key: 'after', label: '写后核对' }, { key: 'state', label: '结果' }], result.receipts, []);
      }
      receiptHost.appendChild(h('div', { class: 'small', style: 'margin-top:8px' }, result.note || '未取得完整回执时请核对系统任务；不会自动重试。'));
      receiptHost.appendChild(h('div', { class: 'muted small', style: 'margin-top:6px' }, '刷新列表核对当前状态；订阅、历史和计划设置保留。'));
    }
    function settled(job) {
      if (!current()) { if (taskState.deletionView && taskState.deletionView.settled !== settled) taskState.deletionView.settled(job); return; }
      status.textContent = '删除任务已返回，请核对逐项回执并刷新状态。'; receipts(job); sync();
    }
    taskState.deletionView = { sync: sync, settled: settled, attach: attach };
    function attach(op) {
      if (!current()) { if (taskState.deletionView && taskState.deletionView.attach !== attach) taskState.deletionView.attach(op); return; }
      if (taskState.activity !== op || !op.job) return;
      watchJob(progressHost, op.job, null, { cancelable: true, clearPollErrorOnSuccess: true,
        preserveCancelledProgress: true, preserveErrorProgress: true,
        onPollError: function () {
          if (!current() || taskState.activity !== op) return;
          status.replaceChildren('任务状态读取失败；删除不会重新提交。', h('button', { class: 'btn mini', type: 'button',
            onclick: function () { if (current() && taskState.activity === op) { status.textContent = '正在重新读取同一任务…'; attach(op); } } }, '重新读取任务状态'));
        },
        onSettled: function (job) {
          if (taskState.activity !== op) return;
          taskState.lastDeletion = job; taskState.activity = null;
          settled(job);
        } });
    }
    function confirm(plan) {
      return new Promise(function (resolve) {
        var overlay = h('div', { class: 'preview-overlay', role: 'dialog', 'aria-modal': 'true', 'aria-label': '确认删除计划任务' });
        var box = h('div', { class: 'preview-box', style: 'width:650px;max-width:100%;min-width:0' });
        var body = h('div', { style: 'padding:12px;overflow:auto;min-height:0;overflow-wrap:anywhere' },
          h('div', null, '将在运行 WebUI 的电脑上删除以下原生计划。共 ' + plan.native_count + ' 项，其中已安装 ' + plan.installed_count + ' 项。'),
          h('div', { class: 'small', style: 'margin-top:8px' }, plan.note || '订阅、历史和计划设置保留。'));
        var list = h('ul', { style: 'padding-left:20px' });
        (plan.items || []).forEach(function (item) { list.appendChild(h('li', null, item.name + ' · ' + (item.state === 'present' ? '存在，将删除' : '原本不存在'))); });
        body.appendChild(list);
        var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
        var accept = h('button', { class: 'btn danger', type: 'button' }, '确认删除');
        var closed = false, observer;
        function close(value) {
          if (closed) return; closed = true; if (observer) observer.disconnect(); overlay.remove();
          if (current()) removeSelected.focus(); resolve(value);
        }
        cancel.addEventListener('click', function () { close(false); });
        accept.addEventListener('click', function () { close(current()); });
        overlay.addEventListener('keydown', function (event) {
          if (event.key === 'Escape' || event.key === 'Enter') { event.preventDefault(); event.stopPropagation(); if (event.key === 'Escape') close(false); }
          if (event.key === 'Tab') { event.preventDefault(); (document.activeElement === cancel ? accept : cancel).focus(); }
        });
        box.appendChild(h('div', { class: 'preview-caption' }, '确认删除计划任务')); box.appendChild(body);
        box.appendChild(h('div', { class: 'toolbar', style: 'padding:12px;justify-content:flex-end;flex-wrap:wrap' }, cancel, accept));
        overlay.appendChild(box); host.appendChild(overlay); cancel.focus();
        observer = new MutationObserver(function () { if (!current() || !overlay.isConnected) close(false); });
        observer.observe(host, { childList: true });
      });
    }
    function start(ids) {
      if (busy() || !complete || taskState.needsRefresh || !current()) return;
      var payload = ids ? { scope: 'selected', ids: ids.slice() } : { scope: 'all' };
      if (ids && !ids.length) return;
      var op = { phase: 'preview', job: '' }; taskState.deletionError = ''; taskState.activity = op; sync();
      status.textContent = '正在由服务器核对删除范围…';
      post('/api/tasks/delete-plan', payload).then(function (plan) {
        if (!current() || taskState.activity !== op) return false;
        if (!plan || !/^[a-f0-9]{64}$/.test(plan.plan_id) || !Array.isArray(plan.items)) throw new Error('未取得可确认的删除计划');
        op.expires = Date.now() + Number(plan.expires_in || 0) * 1000;
        return confirm(plan).then(function (accepted) {
          if (!accepted || !current() || taskState.activity !== op) return;
          if (Date.now() >= op.expires) throw new Error('删除计划已过期，请重新预览');
          op.phase = 'submitting'; status.textContent = '正在提交一次性删除计划；不会自动重发。';
          return post('/api/tasks/delete-execute', { plan_id: plan.plan_id, confirmed: true }).then(function (result) {
            if (!result || !result.job) throw new Error('未取得任务标识，请核对系统状态；不要直接重发。');
            op.job = result.job; op.phase = 'running'; attach(op);
          });
        });
      }).catch(function (error) {
        if (op.phase === 'submitting') taskState.needsRefresh = true;
        taskState.deletionError = (op.phase === 'submitting' ? '提交结果未核实，请先核对系统任务，勿直接重试。' : '') + error.message;
        if (current()) status.textContent = taskState.deletionError;
      }).finally(function () {
        if (taskState.activity === op && !op.job) {
          taskState.activity = null;
          if (current() && !taskState.deletionError) status.textContent = '已取消本次删除确认；未提交删除。';
        }
        sync();
      });
    }
    removeSelected.addEventListener('click', function () { taskState.deletionError = ''; start(Array.from(selected)); });
    removeAll.addEventListener('click', function () { taskState.deletionError = ''; start(null); });
    if (taskState.deletionError) status.textContent = taskState.deletionError;
    receipts(taskState.lastDeletion); if (activity && activity.job) attach(activity); sync();
    return { all: all, checkbox: rowCheckbox, busy: busy, start: start,
      register: function (button) { controls.push(button); sync(); } };
  }

  var tasksRenderGeneration = 0;
  function renderTasks(host) {
    var generation = ++tasksRenderGeneration;
    function current() { return state.route === 'tasks' && generation === tasksRenderGeneration && host.isConnected; }
    var loading = h('div');
    host.replaceChildren(loading);
    setLoading(loading, '正在读取计划任务…');
    if (state.tasks.testing) mountCollection(state.tasks.testing);
    api('/api/tasks').then(function (data) {
      if (!current()) return;
      loading.remove();
      var items = data.tasks || [];
      if (!items.length) {
        host.appendChild(empty('暂无计划任务。'));
        return;
      }
      var deletion = mountTaskDeletion(host, data, current);
      function resultLabel(result) {
        if (!result || !result.status) return '—';
        var names = { success: '成功', partial: '部分成功', failed: '失败', skipped: '跳过',
          cancelled: '已取消', busy: '未执行', running: '执行中', stale: '上次未完成' };
        var text = names[result.status] || '未知';
        if ((result.status === 'success' || result.status === 'partial' || result.status === 'failed')
            && typeof result.total === 'number' && result.total > 0) {
          text += ' ' + (typeof result.succeeded === 'number' ? result.succeeded : 0) + '/' + result.total;
        }
        var finished = String(result.finished_at || result.started_at || '');
        if (finished.length >= 16) text += ' · ' + finished.slice(5, 16);
        return text;
      }
      function resultDetail(result) {
        if (!result) return '暂无采集结果';
        var lines = ['状态：' + resultLabel(result), result.summary || '无摘要'];
        (Array.isArray(result.failures) ? result.failures : []).slice(0, 20).forEach(function (item) {
          lines.push('· ' + (item.name || '对象') + '：' + (item.reason || '执行失败'));
        });
        if (result.started_at) lines.push('开始：' + result.started_at);
        if (result.finished_at) lines.push('结束：' + result.finished_at);
        return lines.join('\n');
      }
      function showTaskResult(item) {
        var result = item.last_result;
        if (!result || !current()) return;
        var overlay = h('div', { class: 'preview-overlay', role: 'dialog', 'aria-modal': 'true', 'aria-label': '采集结果' });
        var box = h('div', { class: 'preview-box', style: 'width:600px;max-width:100%;min-width:0' });
        var caption = h('div', { class: 'preview-caption' }, h('span', { class: 'ellipsis' },
          '采集结果 · ' + (item.label || '定时任务')));
        var close = h('button', { class: 'btn', type: 'button' }, '关闭');
        caption.appendChild(close);
        var body = h('div', { style: 'padding:12px;overflow:auto;min-height:0;overflow-wrap:anywhere' },
          h('div', { class: 'row-title' }, resultLabel(result)),
          h('div', { class: 'small', style: 'margin-top:8px' }, result.summary || '无摘要'));
        var failures = Array.isArray(result.failures) ? result.failures : [];
        if (failures.length) {
          body.appendChild(h('div', { class: 'small', style: 'margin-top:10px;font-weight:600' }, '失败原因：'));
          var list = h('ul', { style: 'padding-left:20px;margin-top:6px' });
          failures.slice(0, 50).forEach(function (failure) {
            list.appendChild(h('li', { style: 'margin-top:4px' },
              (failure.name ? failure.name + '：' : '') + (failure.reason || '执行失败')));
          });
          body.appendChild(list);
        }
        if (result.started_at || result.finished_at) {
          body.appendChild(h('div', { class: 'muted small', style: 'margin-top:10px' },
            '开始：' + (result.started_at || '-') + ' · 结束：' + (result.finished_at || '-')));
        }
        box.appendChild(caption); box.appendChild(body); overlay.appendChild(box); host.appendChild(overlay);
        function closeBox() { overlay.remove(); }
        close.addEventListener('click', closeBox);
        overlay.addEventListener('click', function (event) { if (event.target === overlay) closeBox(); });
        close.focus();
      }
      function startTaskTest(item, button) {
        if (deletion.busy() || state.tasks.testing || !current()) return;
        var description = '使用当前设置真实执行一次，可能访问对应平台或备份目录并写入本地结果。';
        if (!window.confirm('「' + item.label + '」' + description + '\n\n不会改动已安装的 Windows 计划任务。是否继续？')) return;
        var test = { id: item.id, job: '', label: item.label || '', started: Date.now() };
        state.tasks.testing = test;
        state.tasks.deletionView.sync();
        if (test.id !== 'tcdoc') button.textContent = test.id === 'quark' ? '备份中…' : '采集中…';
        mountCollection(test);
        post('/api/tasks/run', { id: item.id, confirmed: true, mode: 'full' }).then(function (result) {
          if (!result || !result.job) throw new Error('未取得任务标识');
          test.job = result.job;
          if (state.tasks.testing !== test) return;
          if (test.attach) {
            test.attach();
            delete test.attach;
          } else if (state.route === 'tasks' && host.isConnected) renderTasks(host);
        }).catch(function (error) {
          if (state.tasks.testing === test) state.tasks.testing = null;
          toast('测试启动失败：' + error.message, 'error');
          if (state.route === 'tasks' && host.isConnected) renderTasks(host);
        });
      }
      var columns = [
        { key: 'label', label: '任务' },
        { key: 'usage', label: '用途' },
        { key: 'schedule', label: '计划' },
        { key: 'installed', label: '状态', bool: true },
        { key: 'next_run', label: '下次运行' },
        { key: 'last_result', label: '上次采集' }
      ];
      var rows = sortRows(items, columns, state.tasks);
      var taskRows = new Map();
      var head = h('tr', null, h('th', { style: 'width:32px;padding:4px' }, deletion.all));
      columns.forEach(function (column) {
        var mark = state.tasks.order === column.key
          ? (state.tasks.asc ? ' ↑' : ' ↓') : '';
        head.appendChild(h('th', {
          class: 'sortable',
          onclick: function () {
            cycleSort(state.tasks, column.key);
            // 表头只重排当前十行，保留顶部进度、取消状态和同一轮轮询。
            sortRows(items, columns, state.tasks).forEach(function (row) {
              body.appendChild(taskRows.get(row.id));
            });
            columns.forEach(function (col, index) {
              head.cells[index + 1].textContent = col.label + (state.tasks.order === col.key
                ? (state.tasks.asc ? ' ↑' : ' ↓') : '');
            });
          }
        }, column.label + mark));
      });
      head.appendChild(h('th', null, '操作'));
      var body = h('tbody');
      rows.forEach(function (item) {
        var action = h('button', { class: 'btn mini', type: 'button' }, '设置');
        deletion.register(action);
        action.addEventListener('click', function () {
          if (!deletion.busy() && current()) openTaskForm(item);
        });
        var testBtn = h('button', { class: 'btn mini', type: 'button' }, '测试');
        if (state.tasks.testing && state.tasks.testing.id === item.id && item.id !== 'tcdoc') {
          testBtn.textContent = item.id === 'quark' ? '备份中…' : '采集中…';
        }
        testBtn.disabled = !!state.tasks.testing;
        testBtn.title = '使用当前设置真实执行一次该定时任务';
        testBtn.addEventListener('click', function () {
          startTaskTest(item, testBtn);
        });
        deletion.register(testBtn);
        var actionBar = h('span', { style: 'display:flex;flex-wrap:wrap;gap:6px' }, testBtn, action);
        var result = item.last_result || null;
        var resultCell = h('td', { 'data-label': '上次采集', class: 'small',
          style: 'overflow-wrap:anywhere' + (result ? ';cursor:pointer' : ''),
          title: resultDetail(result) }, resultLabel(result));
        if (result) resultCell.addEventListener('click', function () {
          if (current()) showTaskResult(item);
        });
        var tr = h('tr', null,
          h('td', { 'data-label': '选择', style: 'padding:4px' }, deletion.checkbox(item)),
          h('td', { 'data-label': '任务', style: 'overflow-wrap:anywhere' }, item.label || '-'),
          h('td', { 'data-label': '用途', class: 'muted small', style: 'overflow-wrap:anywhere' }, item.usage || '-'),
          h('td', { 'data-label': '计划', style: 'overflow-wrap:anywhere' }, item.schedule || '-'),
          h('td', { 'data-label': '状态' }, item.installed === null || item.query_state === 'unknown' ? '未知' : item.installed ? '已安装' : '未安装'),
          h('td', { 'data-label': '下次运行', style: 'overflow-wrap:anywhere' }, item.next_run || '-'),
          resultCell,
          h('td', { 'data-label': '操作', style: 'white-space:nowrap' }, actionBar));
        taskRows.set(item.id, tr);
        body.appendChild(tr);
      });
      var taskTable = h('table', { class: 'db-table task-overview-table task-readable-table', style: 'min-width:0;table-layout:fixed;width:100%' }, h('thead', null, head), body);
      var taskWidths = h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' });
      host.appendChild(h('div', { class: 'table-wrap' }, taskTable)); host.appendChild(taskWidths);
      columnTools(taskTable, taskWidths, [{ key: 'row_no', label: '' }].concat(columns, [{ key: 'action', label: '操作' }]), rows,
        [0.4, 1, 1.2, 1, 0.7, 1, 1, 1.2]);
      host.appendChild(h('div', { class: 'muted small', style: 'margin-top:8px' },
        '安装 / 更新 / 删除会操作运行 WebUI 电脑上的 Windows 计划任务；'
        + '「测试」使用当前设置真实执行一次，与桌面端「任务」页共用结果记录。'));

      function openTaskForm(item) {
        var overlay = h('div', {
          class: 'preview-overlay', role: 'dialog', 'aria-modal': 'true',
          'aria-label': item.label || '定时任务'
        });
        var box = h('div', {
          class: 'preview-box', style: 'width:560px;max-width:100%;min-width:0'
        });
        var caption = h('div', { class: 'preview-caption' },
          h('span', { class: 'ellipsis' }, item.label || '定时任务'),
          h('button', { class: 'btn', type: 'button' }, '关闭'));
        var closeBtn = caption.lastChild;
        var form = h('div', { style: 'padding:12px;overflow:auto;min-height:0' },
          h('div', { class: 'loading', text: '正在读取计划设置…' }));
        var footer = h('div', {
          style: 'padding:12px;display:flex;gap:8px;justify-content:flex-end;flex-shrink:0;flex-wrap:wrap'
        });
        var busy = false;
        var dirty = false;
        var originalFocus = document.activeElement, formObserver;
        function close(force) {
          if (busy && !force) return false;
          if (!force && dirty && !window.confirm('放弃尚未保存的计划设置？')) return false;
          document.removeEventListener('keydown', onKey);
          if (formObserver) formObserver.disconnect();
          overlay.remove();
          if (originalFocus && originalFocus.isConnected) originalFocus.focus();
          return true;
        }
        function onKey(event) {
          if (event.key === 'Escape') { event.preventDefault(); close(false); }
          if (event.key === 'Tab') {
            var focusable = Array.from(box.querySelectorAll('button,input,select,[tabindex="0"]'))
              .filter(function (element) { return !element.disabled && element.getClientRects().length; });
            var first = focusable[0], last = focusable[focusable.length - 1];
            if (event.shiftKey && document.activeElement === first) {
              event.preventDefault(); last.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
              event.preventDefault(); first.focus();
            }
          }
        }
        box.appendChild(caption);
        box.appendChild(form);
        box.appendChild(footer);
        overlay.appendChild(box);
        host.appendChild(overlay);
        formObserver = new MutationObserver(function () { if (!current() || !overlay.isConnected) close(true); });
        formObserver.observe(host, { childList: true });
        closeBtn.addEventListener('click', function () { close(false); });
        overlay.addEventListener('click', function (event) {
          if (event.target === overlay) close(false);
        });
        document.addEventListener('keydown', onKey);

        api('/api/tasks/schedule?id=' + encodeURIComponent(item.id))
          .then(function (schedule) {
            if (!overlay.isConnected) return;
            var maxTimes = Math.max(1, Number(schedule.max_times) || 6);
            var timePattern = /^([01]\d|2[0-3]):[0-5]\d$/;
            var initialTimes = Array.isArray(schedule.times) && schedule.times.length
              ? schedule.times.slice()
              : [schedule.time || '09:00'].concat(
                Array.isArray(schedule.extra_times) ? schedule.extra_times : []);
            initialTimes = initialTimes.filter(function (value) {
              return timePattern.test(String(value || '').trim());
            }).slice(0, maxTimes);
            if (!initialTimes.length) initialTimes = ['09:00'];
            var dailyCheck = h('input', {
              type: 'checkbox', checked: schedule.mode !== 'interval',
              'aria-label': '每天定时'
            });
            var intervalCheck = h('input', {
              type: 'checkbox',
              checked: schedule.mode === 'interval' || schedule.mode === 'both',
              'aria-label': '按间隔循环',
              disabled: !schedule.interval_supported
            });
            var intervalInput = h('input', {
              class: 'input', style: 'width:100%', type: 'number',
              min: '1', max: '1439', value: String(schedule.interval || 30),
              'aria-label': '循环间隔（分钟）'
            });
            var timeList = h('div', { style: 'display:grid;gap:6px;margin-top:6px;min-width:0' });
            var timeRows = [];
            var addTimeBtn = h('button', { class: 'btn', type: 'button' }, '添加时间');
            var dailyRow = h('div', {
              style: 'display:flex;align-items:center;gap:8px;margin-top:10px'
            }, h('label', { style: 'display:flex;align-items:center;gap:6px' },
              dailyCheck, '每天定时'));
            var timeSection = h('div', { style: 'min-width:0' },
              h('div', { class: 'muted small', style: 'margin-top:10px' },
                '每天时间点（HH:MM，可添加或删除）'),
              timeList,
              h('div', { style: 'margin-top:8px' }, addTimeBtn));
            var intervalRow = h('div', {
              style: 'display:flex;align-items:center;gap:8px;margin-top:12px'
            }, h('label', { style: 'display:flex;align-items:center;gap:6px' },
              intervalCheck, '按间隔循环'));
            var intervalSection = h('div', { style: 'min-width:0' },
              h('div', { class: 'muted small', style: 'margin-top:10px' },
                '循环间隔（分钟，1–1439）'),
              intervalInput);
            function addTimeRow(value) {
              var input = h('input', {
                class: 'input', type: 'time', value: value || '09:00',
                'aria-label': '每天时间点', style: 'flex:1;min-width:0'
              });
              var remove = h('button', { class: 'btn', type: 'button' }, '删除');
              remove.setAttribute('aria-label', '删除时间点');
              var row = h('div', {
                style: 'display:flex;align-items:center;gap:8px;min-width:0'
              }, input, remove);
              var entry = { row: row, input: input, remove: remove };
              remove.addEventListener('click', function () {
                if (timeRows.length <= 1) return;
                var index = timeRows.indexOf(entry);
                if (index >= 0) timeRows.splice(index, 1);
                row.remove();
                edited();
              });
              timeRows.push(entry);
              timeList.appendChild(row);
              return entry;
            }
            initialTimes.forEach(addTimeRow);
            addTimeBtn.addEventListener('click', function () {
              if (timeRows.length >= maxTimes) return;
              var used = new Set(timeRows.map(function (entry) { return entry.input.value; }));
              var last = timeRows.length ? timeRows[timeRows.length - 1].input.value : '09:00';
              var parts = timePattern.test(last) ? last.split(':').map(Number) : [9, 0];
              var candidate = null;
              for (var step = 1; step <= 23; step += 1) {
                var hour = (parts[0] + step) % 24;
                var text = (hour < 10 ? '0' : '') + hour + ':' +
                  (parts[1] < 10 ? '0' : '') + parts[1];
                if (!used.has(text)) { candidate = text; break; }
              }
              addTimeRow(candidate || last);
              edited();
            });
            var collection = schedule.collection;
            var collectionRows = h('div', { style: 'min-width:0' });
            var collectionInputs = [];
            var collectionStatus = h('div', {
              class: 'muted small', role: 'status', style: 'margin-top:8px'
            });
            if (collection) {
              (collection.fields || []).forEach(function (field) {
                var current = Object.prototype.hasOwnProperty.call(collection.values || {}, field.name)
                  ? collection.values[field.name] : field.default;
                var row = h('div', { style: 'margin-top:12px;min-width:0' });
                var label = h('div', { class: 'small', style: 'margin-bottom:4px' },
                  (field.label || field.name) + (field.required ? ' *' : ''));
                row.appendChild(label);
                if (field.type === 'multiselect') {
                  var selected = new Set((Array.isArray(current) ? current : []).map(String));
                  var choices = h('div', {
                    style: 'max-height:192px;overflow:auto;display:grid;gap:6px;min-width:0',
                    role: 'group', 'aria-label': field.label || field.name
                  });
                  var inputs = (field.choices || []).map(function (choice) {
                    var input = h('input', {
                      type: 'checkbox', value: String(choice.value),
                      checked: selected.has(String(choice.value)), name: field.name
                    });
                    choices.appendChild(h('label', {
                      style: 'display:flex;align-items:flex-start;gap:8px;min-width:0'
                    }, input, h('span', { style: 'overflow-wrap:anywhere;min-width:0' },
                      choice.label || String(choice.value))));
                    return input;
                  });
                  row.appendChild(choices);
                  if (!inputs.length) row.appendChild(h('div', { class: 'muted small' },
                    field.empty_hint || '尚无可选对象，请先在对应采集页保存一次结果。'));
                  collectionInputs.push({ field: field, inputs: inputs });
                } else if (field.type === 'int' || field.type === 'select') {
                  var control = field.type === 'int'
                    ? h('input', {
                      class: 'input', type: 'number', step: '1', min: field.min,
                      max: field.max, value: current == null ? '' : String(current)
                    })
                    : h('select', { class: 'select' });
                  if (field.type === 'select') {
                    (field.choices || []).forEach(function (choice) {
                      control.appendChild(h('option', {
                        value: String(choice.value),
                        selected: String(choice.value) === String(current)
                      }, choice.label || String(choice.value)));
                    });
                  }
                  control.name = field.name;
                  control.setAttribute('aria-label', field.label || field.name);
                  control.style.width = '100%';
                  row.appendChild(control);
                  collectionInputs.push({ field: field, control: control });
                } else {
                  collectionInputs.push({ field: field, unsupported: true });
                }
                collectionRows.appendChild(row);
              });
              collectionRows.appendChild(collectionStatus);
              if (collection.hint) collectionRows.appendChild(
                h('div', { class: 'small', style: 'margin-top:8px' }, collection.hint));
            }
            function readCollection() {
              var result = {};
              var error = '';
              collectionInputs.forEach(function (entry) {
                var field = entry.field;
                var value;
                if (entry.unsupported) {
                  error = '采集设置无法显示，请刷新页面后重试';
                  return;
                }
                if (entry.inputs) {
                  value = entry.inputs.filter(function (input) { return input.checked; })
                    .map(function (input) { return input.value; });
                  if (field.required && !value.length) {
                    error = '请至少勾选一项' + (field.label || '采集对象');
                  }
                } else if (field.type === 'int') {
                  value = Number(entry.control.value);
                  if (!entry.control.value || !Number.isInteger(value) ||
                      value < field.min || value > field.max) {
                    error = (field.label || field.name) + '需在 ' + field.min + '–' + field.max + ' 之间';
                  }
                } else {
                  var choice = (field.choices || []).find(function (option) {
                    return String(option.value) === entry.control.value;
                  });
                  if (!choice) error = '请选择' + (field.label || field.name);
                  value = choice ? choice.value : null;
                }
                result[field.name] = value;
              });
              return { values: result, error: error };
            }
            function collectionSummary(reading) {
              return collectionInputs.filter(function (entry) { return !!entry.inputs; })
                .map(function (entry) {
                  var selected = new Set(reading.values[entry.field.name] || []);
                  var text = (entry.field.label || entry.field.name) + '：';
                  if (entry.field.summary === 'labels') {
                    var names = (entry.field.choices || []).filter(function (choice) {
                      return selected.has(String(choice.value));
                    }).map(function (choice) { return choice.label || String(choice.value); });
                    return text + (names.length ? names.join('、') : '未勾选');
                  }
                  return text + selected.size + ' 个';
                }).join('；');
            }
            function readSchedule() {
              var daily = dailyCheck.checked;
              var interval = intervalCheck.checked;
              if (!daily && !interval) {
                return { error: '请至少启用每天定时或按间隔循环' };
              }
              var times = [];
              var invalid = false;
              var duplicate = false;
              timeRows.forEach(function (entry) {
                var value = String(entry.input.value || '').trim();
                if (!timePattern.test(value)) invalid = true;
                else if (times.indexOf(value) >= 0) duplicate = true;
                else times.push(value);
              });
              if (daily && invalid) {
                return { error: '请填写有效的每天时间点，例如 09:30' };
              }
              if (daily && duplicate) {
                return { error: '每天时间点存在重复，请调整后再保存' };
              }
              if (daily && !times.length) return { error: '至少需要一个每天时间点' };
              times.sort();
              var rawInterval = Number(intervalInput.value);
              var intervalValid = Number.isInteger(rawInterval) &&
                rawInterval >= 1 && rawInterval <= 1439;
              if (interval && !intervalValid) {
                return { error: '间隔需在 1–1439 分钟之间' };
              }
              return {
                mode: daily && interval ? 'both' : daily ? 'daily' : 'interval',
                times: times.length ? times : ['09:00'],
                time: times[0] || '09:00',
                interval: intervalValid ? rawInterval : 30,
                error: ''
              };
            }
            function scheduleSummary(reading) {
              var parts = [];
              if (reading.mode === 'daily' || reading.mode === 'both') {
                parts.push('每天 ' + reading.times.join(' / '));
              }
              if (reading.mode === 'interval' || reading.mode === 'both') {
                parts.push('每 ' + reading.interval + ' 分钟');
              }
              return parts.join(' · ');
            }
            function syncMode() {
              var daily = dailyCheck.checked;
              var interval = intervalCheck.checked;
              timeSection.style.display = daily ? '' : 'none';
              intervalSection.style.display = interval ? '' : 'none';
              addTimeBtn.disabled = busy || !daily || timeRows.length >= maxTimes;
              addTimeBtn.title = timeRows.length >= maxTimes
                ? ('最多 ' + maxTimes + ' 个时间点') : '';
              timeRows.forEach(function (entry) {
                entry.input.disabled = busy || !daily;
                entry.remove.disabled = busy || !daily || timeRows.length <= 1;
              });
              intervalInput.disabled = busy || !interval;
            }
            dailyCheck.addEventListener('change', function () { edited(); });
            intervalCheck.addEventListener('change', function () { edited(); });
            var installBtn = h('button', {
              class: 'btn primary', type: 'button'
            }, item.installed ? '更新计划' : '安装计划');
            var deleteBtn = item.installed
              ? h('button', { class: 'btn danger', type: 'button' }, '删除任务')
              : null;
            var cancelBtn = h('button', { class: 'btn', type: 'button' }, '取消');
            cancelBtn.addEventListener('click', function () { close(false); });
            var status = h('div', {
              class: 'small', role: 'alert', style: 'margin-top:8px;color:var(--danger)'
            });
            function syncControls() {
              var reading = readCollection();
              var scheduleReading = readSchedule();
              if (collection) {
                collectionStatus.textContent = reading.error ||
                  (collectionSummary(reading) + ' · * 为必填');
              }
              var error = reading.error || scheduleReading.error || '';
              installBtn.disabled = busy || !!error;
              installBtn.title = error;
              if (deleteBtn) deleteBtn.disabled = busy;
              cancelBtn.disabled = busy;
              closeBtn.disabled = busy;
              dailyCheck.disabled = busy;
              intervalCheck.disabled = busy || !schedule.interval_supported;
              syncMode();
              collectionInputs.forEach(function (entry) {
                (entry.inputs || (entry.control ? [entry.control] : [])).forEach(function (input) {
                  input.disabled = busy;
                });
              });
            }
            function setBusy(value) {
              busy = value;
              installBtn.textContent = value ? '保存中…' : (item.installed ? '更新计划' : '安装计划');
              syncControls();
            }
            function edited() {
              dirty = true;
              status.textContent = '';
              syncControls();
            }
            form.addEventListener('input', edited);
            form.addEventListener('change', edited);

            function submitInstall() {
              if (busy) return;
              var reading = readCollection();
              if (reading.error) {
                status.textContent = reading.error;
                syncControls();
                return;
              }
              var scheduleReading = readSchedule();
              if (scheduleReading.error) {
                status.textContent = scheduleReading.error;
                syncControls();
                return;
              }
              var mode = scheduleReading.mode;
              var times = scheduleReading.times;
              var timeText = scheduleReading.time;
              var interval = scheduleReading.interval;
              var planText = scheduleSummary(scheduleReading);
              if (!window.confirm(
                '将在运行 WebUI 的电脑上' + (item.installed ? '更新' : '安装') +
                '计划任务「' + (item.label || '') + '」：' + planText + '。\n'
                + (collection ? (collectionSummary(reading) + '。\n') : '')
                + '与桌面端共用同一 Windows 计划任务。确定吗？')) {
                return;
              }
              var payload = {
                id: item.id, mode: mode, time: timeText,
                interval: interval, confirmed: true,
                extra_times: times.slice(1)
              };
              if (collection) payload.collection = reading.values;
              setBusy(true);
              post('/api/tasks/install', payload).then(function (result) {
                toast((result && result.message) || '计划已保存', 'success');
                close(true);
                renderTasks(host);
              }).catch(function (error) {
                setBusy(false);
                status.textContent = '保存计划失败：' + error.message + '，请检查设置后重试';
              });
            }

            function submitUninstall() {
              if (busy) return;
              if (close(false)) deletion.start([item.id]);
            }

            installBtn.addEventListener('click', submitInstall);
            if (deleteBtn) deleteBtn.addEventListener('click', submitUninstall);
            form.replaceChildren(
              h('div', { class: 'muted small' }, item.usage || ''),
              h('div', { class: 'muted small', style: 'margin-top:8px' }, '执行方式（可同时启用）'),
              dailyRow,
              timeSection,
              intervalRow,
              intervalSection,
              collectionRows,
              h('div', { class: 'muted small', style: 'margin-top:10px' },
                '操作在运行 WebUI 的电脑上执行；安装 / 更新会同时保存计划设置。'),
              status);
            footer.replaceChildren.apply(footer,
              [deleteBtn, h('span', { style: 'flex:1' }), cancelBtn, installBtn].filter(Boolean));
            syncControls();
            dailyCheck.focus();
          })
          .catch(function (error) {
            if (!overlay.isConnected) return;
            form.replaceChildren(h('div', { class: 'error' },
              '读取计划设置失败：' + error.message),
            h('button', {
              class: 'btn', type: 'button', onclick: function () { close(true); openTaskForm(item); }
            }, '重试'));
          });
      }
    }).catch(function (error) {
      if (!current()) return;
      setError(loading.isConnected ? loading : host, error, function () { renderTasks(host); });
    });

    function mountCollection(test) {
      var backup = test.id === 'quark';
      var runCard = h('div', { class: 'card', style: 'margin:0 0 12px;min-width:0' });
      var title = (test.id === 'tcdoc' ? '完整测试 · ' : '测试 · ') + test.label;
      var heading = h('div', { class: 'row-title' }, title);
      runCard.appendChild(heading);
      var runHost = h('div', { style: 'margin-top:8px', role: 'status' },
        backup ? '正在准备备份…' : '正在准备采集…');
      runCard.appendChild(runHost);
      host.prepend(runCard);
      // 导航栏固定在窗口顶部。只把卡片边缘滚到视口会挡住任务名和计时。
      window.scrollTo(0, 0);
      function active() { return current() && runCard.isConnected && state.tasks.testing === test; }
      function elapsed() {
        if (!active()) return;
        var seconds = Math.max(0, Math.floor((Date.now() - test.started) / 1000));
        heading.textContent = title + ' · 已用 ' + String(Math.floor(seconds / 60)).padStart(2, '0')
          + ':' + String(seconds % 60).padStart(2, '0');
        setTimeout(elapsed, 1000);
      }
      elapsed();
      function attach() {
        if (!active()) return;
        var retries = 0;
        watchJob(runHost, test.job, null, {
          indeterminate: true, cancelable: true, clearPollErrorOnSuccess: true,
          preserveCancelledProgress: true, preserveErrorProgress: true,
          onPollError: function (_error, retry) {
            if (!active()) return;
            // 只重读同一任务。持续失败时停止轮询，不再次提交采集。
            if (retries < 2) {
              retries += 1;
              setTimeout(function () { if (active()) retry(); }, 2000);
              return;
            }
            var again = h('button', { class: 'btn mini', type: 'button' }, '重新读取进度');
            again.addEventListener('click', function () {
              again.remove();
              retries = 0;
              if (active()) retry();
            });
            runHost.appendChild(again);
          },
          onSettled: function (job) {
            if (!active()) return;
            var result = job && job.result;
            state.tasks.testing = null;
            var status = (result && result.status) || (job && job.status);
            toast((result && result.summary) || (job && job.error) || (status === 'cancelled' ? '测试已取消' : '测试已结束'),
              status === 'failed' || status === 'error' ? 'error' :
                ['partial', 'cancelled', 'busy', 'skipped'].includes(status) ? 'warning' : 'success');
            renderTasks(host);
          }
        });
        // 同一轮沿用原取消按钮，切页时保留等待状态，取消请求失败也能恢复重试。
        var cancel = runHost.querySelector('.job-head button');
        if (test.cancelButton) cancel.replaceWith(test.cancelButton);
        else test.cancelButton = cancel;
        var log = runHost.querySelector('.job-log');
        if (log) {
          var history = h('details', null, h('summary', { class: 'muted small', style: 'cursor:pointer' }, '进度记录'));
          log.replaceWith(history);
          history.appendChild(log);
        }
      }
      if (test.job) attach();
      else {
        // 收到任务编号就继续使用当前进度区，避免再次等待系统计划查询。
        test.attach = attach;
        runHost.appendChild(h('div', { class: 'progress is-indeterminate' }, h('i', { style: 'width:35%' })));
      }
    }
  }

  function renderSystem(host) {
    var parent = host;
    var page = h('div');
    host.replaceChildren(page);
    host = page;
    function current() { return page.isConnected && state.route === 'system'; }
    setLoading(host, '正在读取系统信息…');
    Promise.all([
      api('/api/system'),
      api('/api/system/settings')
    ]).then(function (results) {
      if (!current()) return;
      var data = results[0];
      var settings = results[1];
      host.replaceChildren();
      var info = h('div', { class: 'card', style: 'margin-bottom:12px' });
      info.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '版本与目录'));
      [
        ['版本', data.version],
        ['程序目录', data.app_root],
        ['配置目录', data.config_dir],
        ['导出目录', data.export_dir],
        ['工作目录', data.work_dir]
      ].forEach(function (pair) {
        info.appendChild(h('div', { class: 'kv' },
          h('span', { class: 'muted' }, pair[0]),
          h('span', null, pair[1] || '-')));
      });
      host.appendChild(info);

      var webui = h('div', { class: 'card', style: 'margin-bottom:12px' });
      webui.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, 'WebUI'));
      var cfg = data.webui || {};
      var tunnelRows = [
        ['端口', cfg.port],
        ['局域网访问', cfg.lan ? '已开启' : '关闭'],
        ['公网隧道', cfg.tunnel_name || cfg.tunnel || '未启用']
      ];
      if (cfg.tunnel_public_url) {
        tunnelRows.push(['公网地址', cfg.tunnel_public_url]);
      }
      tunnelRows.forEach(function (pair) {
        webui.appendChild(h('div', { class: 'kv' },
          h('span', { class: 'muted' }, pair[0]),
          h('span', null, pair[1])));
      });
      var clients = cfg.tunnel_clients || [];
      if (clients.length) {
        var clientRow = h('div', { class: 'muted small', style: 'margin-top:8px' },
          '隧道客户端：');
        clients.forEach(function (item) {
          clientRow.appendChild(h('span', {
            class: 'badge ' + (item.ready ? 'ok' : 'warn'),
            style: 'margin-left:6px'
          }, item.name + (item.ready ? ' 已安装' : ' 未安装')));
        });
        webui.appendChild(clientRow);
      }
      webui.appendChild(h('div', { class: 'muted small', style: 'margin-top:6px' },
        '隧道由桌面端「WebUI 公网访问」启动 / 停止，本页只读展示。'));
      host.appendChild(webui);

      var backupHost = h('div');
      host.appendChild(backupHost);
      window.SystemBackup.mount(backupHost, { h: h, post: post, watchJob: watchJob });

      var dirs = h('div', { class: 'card', style: 'margin-bottom:12px' });
      dirs.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '目录设置'));
      var workInput = h('input', {
        class: 'input', style: 'width:100%',
        value: settings.work_dir || '',
        placeholder: '工作目录完整路径；留空 = 不修改'
      });
      var exportInput = h('input', {
        class: 'input', style: 'width:100%',
        value: settings.export_dir || '',
        placeholder: '导出目录完整路径；留空 = 不修改'
      });
      var migrateInput = h('input', {
        class: 'input', style: 'width:100%',
        value: settings.migrate_target_dir || '',
        placeholder: '迁移目标目录完整路径；留空 = 不修改'
      });
      workInput.disabled = !!settings.work_dir_locked;
      exportInput.disabled = !!settings.export_dir_locked;
      var saveDirs = h('button', { class: 'btn primary', type: 'button' },
        '保存目录');
      dirs.appendChild(h('div', { class: 'muted small', style: 'margin-bottom:4px' },
        '工作目录' + (settings.work_dir_locked ? '（已锁定）' : '')));
      dirs.appendChild(workInput);
      dirs.appendChild(h('div', { class: 'muted small', style: 'margin:8px 0 4px' },
        '导出目录' + (settings.export_dir_locked ? '（已锁定）' : '')));
      dirs.appendChild(exportInput);
      dirs.appendChild(h('div', { class: 'muted small', style: 'margin:8px 0 4px' },
        '迁移目标目录（文件迁移）'));
      dirs.appendChild(migrateInput);
      dirs.appendChild(h('div', { class: 'toolbar', style: 'margin-top:8px' },
        h('span', { class: 'muted small' },
          '目录必须已存在；修改后立即影响扫描与导出路径，并与桌面端共用。'),
        h('span', { style: 'flex:1' }), saveDirs));
      saveDirs.addEventListener('click', function () {
        if (!window.confirm('保存后会立即影响扫描与导出路径，确定保存目录设置？')) {
          return;
        }
        saveDirs.disabled = true;
        post('/api/system/dirs', {
          work_dir: workInput.value.trim(),
          export_dir: exportInput.value.trim(),
          migrate_target_dir: migrateInput.value.trim(),
          confirmed: true
        }).then(function (result) {
          saveDirs.disabled = false;
          toast('目录设置已保存', 'success');
          if (current()) renderSystem(parent);
        }).catch(function (error) {
          saveDirs.disabled = false;
          toast('保存失败：' + error.message, 'error');
        });
      });
      host.appendChild(dirs);

      var themeCard = h('div', { class: 'card' });
      themeCard.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '外观主题'));
      var themeCurrent = settings.theme_follow_system ? 'auto' : settings.theme;
      var themeSel = h('select', { class: 'select' },
        [['light', '浅色'], ['dark', '深色'], ['auto', '跟随系统']].map(
          function (pair) {
            return h('option', {
              value: pair[0], selected: pair[0] === themeCurrent
            }, pair[1]);
          }));
      var saveTheme = h('button', { class: 'btn primary', type: 'button' },
        '保存主题');
      themeCard.appendChild(h('div', { class: 'toolbar' },
        themeSel, saveTheme,
        h('span', { class: 'muted small' },
          '主题写入桌面端配置；桌面端若启用定时切换，以其设置为准。')));
      saveTheme.addEventListener('click', function () {
        saveTheme.disabled = true;
        post('/api/system/theme', { theme: themeSel.value })
          .then(function () {
            saveTheme.disabled = false;
            state.theme = themeSel.value;
            localStorage.setItem('webui-theme', state.theme);
            applyTheme();
            toast('主题已保存', 'success');
          }).catch(function (error) {
            saveTheme.disabled = false;
            toast('保存失败：' + error.message, 'error');
          });
      });
      host.appendChild(themeCard);

      var windowTransitionsHost = h('div');
      host.appendChild(windowTransitionsHost);
      renderDesktopOnly(windowTransitionsHost, '窗口过渡',
        '桌面端默认使用系统窗口动画，可在桌面端「全局设置 → 窗口过渡」关闭；'
        + '此设置仅影响桌面主窗口。');

      var deps = h('details', { class: 'card', style: 'margin-top:12px', 'data-dependency-settings': 'true' });
      deps.appendChild(h('summary', { class: 'row-title', style: 'cursor:pointer' }, '依赖与组件'));
      var depHost = h('div', { style: 'margin-top:8px' });
      deps.appendChild(depHost);
      var depState = h('div', { class: 'small', role: 'status', 'aria-live': 'polite' });
      var depJobHost = h('div');
      var depFeedback = h('div', { style: 'flex-basis:100%;min-width:0' }, depState, depJobHost);
      deps.appendChild(depFeedback);
      host.appendChild(deps);
      var localLLMHost = h('div');
      host.appendChild(localLLMHost);
      window.FMJJLocalLLM.mountSettings(localLLMHost, {
        h: h, api: api, post: post, watchJob: watchJob, toast: toast
      });
      var depBusy = false, depInstallButtons = [], activeDependencyKey = '';
      function syncDependencyActions() {
        depInstallButtons.forEach(function (button) { button.disabled = depBusy; });
      }
      function installDependency(item, button) {
        if (depBusy) return;
        depBusy = true;
        activeDependencyKey = item.key;
        button.closest('[data-dependency-key]').appendChild(depFeedback);
        syncDependencyActions();
        depState.textContent = '正在准备安装 ' + item.name + '…';
        depJobHost.replaceChildren(h('div', { class: 'progress is-indeterminate',
          role: 'progressbar', 'aria-label': '安装 ' + item.name }, h('i', { style: 'width:35%' })));
        post('/api/system/deps/install', { key: item.key }).then(function (result) {
          watchJob(depJobHost, result.job, function (job) {
            depState.textContent = (job.result || {}).summary || item.name + ' 已安装并通过校验';
            toast(depState.textContent, 'success');
          }, {
            cancelable: true, indeterminate: true,
            onPollError: function (error, resume) {
              depState.textContent = '读取安装进度失败：' + error.message + '。任务可能仍在运行，请重试连接。';
              var reconnect = h('button', { class: 'btn', type: 'button' }, '重试连接');
              reconnect.addEventListener('click', function () {
                reconnect.remove();
                depState.textContent = '正在重新读取安装进度…';
                resume();
              });
              depJobHost.appendChild(reconnect);
            },
            onSettled: function (job) {
              depBusy = false;
              syncDependencyActions();
              if (job.status === 'done') {
                depJobHost.replaceChildren();
                loadDependencies();
              }
              else {
                depState.textContent = job.status === 'cancelled' ? '已取消，可重新安装'
                  : item.name + ' 安装失败：' + (job.error || '请检查网络后重试');
                button.textContent = '重试';
              }
            }
          });
        }).catch(function (error) {
          depBusy = false;
          syncDependencyActions();
          depJobHost.replaceChildren();
          depState.textContent = item.name + ' 安装失败：' + error.message;
          button.textContent = '重试';
        });
      }
      function loadDependencies() {
        depHost.replaceChildren(h('div', { class: 'loading' }, '正在检测依赖…'));
        api('/api/system/deps').then(function (result) {
        depHost.replaceChildren();
        depInstallButtons = [];
        (result.items || []).forEach(function (item) {
          var badge = h('span', { class: 'badge ' + (item.ok ? 'ok' : item.optional ? '' : 'warn') },
            item.ok ? '已就绪' : item.optional ? '可选' : '未就绪');
          var row = h('div', {
            'data-dependency-key': item.key,
            style: 'display:flex;flex-wrap:wrap;gap:8px;align-items:baseline;'
              + 'padding:6px 0;border-bottom:1px solid var(--border)'
          },
            h('span', { style: 'min-width:110px;font-weight:bold' }, item.name),
            badge,
            h('span', { class: 'muted small' }, item.usage || ''),
            h('span', { style: 'flex:1' }),
            h('span', { class: 'muted small' }, item.detail || ''));
          if (item.can_install) {
            var install = h('button', { class: 'btn', type: 'button' }, '安装');
            install.addEventListener('click', function () { installDependency(item, install); });
            depInstallButtons.push(install);
            row.appendChild(install);
          }
          if (item.local_llm_kind) {
            var actions = h('div', { style: 'flex-basis:100%;min-width:0' });
            row.appendChild(actions);
            window.FMJJLocalLLM.mountQuickActions(actions, {
              h: h, api: api, post: post, watchJob: watchJob, toast: toast,
              onStatus: function (data) {
                var ready = item.local_llm_kind === 'runtime'
                  ? (data.runtimes || []).some(function (runtime) { return runtime.installed; })
                  : Boolean((data.models || []).length);
                badge.className = 'badge ' + (ready ? 'ok' : '');
                badge.textContent = ready ? '已就绪' : '可选';
              }
            }, item.local_llm_kind);
          }
          if (item.key === activeDependencyKey) row.appendChild(depFeedback);
          depHost.appendChild(row);
        });
        syncDependencyActions();
        depHost.appendChild(h('div', {
          class: 'muted small', style: 'margin-top:8px'
        }, result.note || ''));
      }).catch(function (error) {
        var retry = h('button', { class: 'btn', type: 'button' }, '重试');
        retry.addEventListener('click', loadDependencies);
        depHost.replaceChildren(h('div', { class: 'error' },
          '依赖检测失败：' + error.message), retry);
      });
      }
      loadDependencies();

      host.appendChild(h('div', { class: 'muted small' }, settings.note || ''));
    }).catch(function (error) {
      if (!current()) return;
      setError(host, error, function () { renderSystem(parent); });
    });
  }

  function columnTools(table, footer, columns, records, weights, options) {
    options = options || {};
    var scrollable = options.allowHorizontalScroll === true;
    var group = h('colgroup');
    function readableWidths() {
      var measure = document.createElement('canvas').getContext('2d');
      var cellFont = getComputedStyle(table).font;
      var headerFont = getComputedStyle(table.querySelector('th') || table).font;
      return columns.map(function (column) {
        if (column.key === 'row_no') return 48;
        measure.font = headerFont;
        var width = measure.measureText(column.label).width + 28;
        measure.font = cellFont;
        records.forEach(function (row) {
          var text = row[column.key] == null ? '' : String(row[column.key]);
          width = Math.max(width, measure.measureText(text.slice(0, 300)).width + 24);
        });
        return Math.ceil(Math.min(520, Math.max(120, width)));
      });
    }
    var defaults = scrollable ? readableWidths() : columns.map(function (column) {
      return column.key === 'row_no' ? 0.5 : 1;
    });
    if (weights.length !== columns.length) {
      weights.splice.apply(weights, [0, weights.length].concat(defaults));
    }
    columns.forEach(function () { group.appendChild(h('col')); });
    table.insertBefore(group, table.firstChild);
    function apply() {
      var total = weights.reduce(function (sum, value) { return sum + value; }, 0) || 1;
      var fixed = scrollable ? columns.reduce(function (sum, column, i) {
        return sum + (column.key === 'row_no' ? weights[i] : 0);
      }, 0) : 0;
      if (scrollable) {
        // Preserve readable widths; extra viewport space belongs to data columns.
        table.style.minWidth = total + 'px';
        table.style.width = '100%';
        table.style.tableLayout = 'fixed';
      }
      Array.from(group.children).forEach(function (col, i) {
        if (!scrollable) col.style.width = (100 * weights[i] / total) + '%';
        else if (columns[i].key === 'row_no') col.style.width = weights[i] + 'px';
        else {
          var share = weights[i] / (total - fixed);
          col.style.width = 'calc(' + (100 * share) + '% - ' + (fixed * share) + 'px)';
        }
      });
    }
    function fit() {
      if (scrollable) {
        weights.splice.apply(weights, [0, weights.length].concat(readableWidths()));
      } else {
        columns.forEach(function (column, i) {
          weights[i] = Math.min(40, Math.max(column.label.length, 4,
            Math.max.apply(null, records.map(function (row) {
              return String(row[column.key] == null ? '' : row[column.key]).length;
            }))));
        });
      }
      apply();
    }
    function reset() {
      weights.splice.apply(weights, [0, weights.length].concat(defaults));
      apply();
    }
    table.querySelector('thead').addEventListener('contextmenu', function (event) {
      event.preventDefault();
      var menu = h('div', { class: 'card', role: 'menu',
        style: 'position:fixed;pointer-events:auto;z-index:100;left:' + Math.max(0, Math.min(event.clientX, window.innerWidth - 220))
          + 'px;top:' + Math.max(0, Math.min(event.clientY, window.innerHeight - 80)) + 'px' },
        h('button', { class: 'btn mini', type: 'button', role: 'menuitem',
          onclick: function () { closeMenu(); fit(); } }, '列宽自适应'),
        h('button', { class: 'btn mini', type: 'button', role: 'menuitem',
          onclick: function () { closeMenu(); reset(); } }, '重置列宽'));
      var closing = false;
      function closeMenu() {
        if (closing) return;
        closing = true;
        menu.remove();
      }
      menu.addEventListener('focusout', function (focusEvent) {
        if (!menu.contains(focusEvent.relatedTarget)) closeMenu();
      });
      menu.addEventListener('keydown', function (keyEvent) {
        if (keyEvent.key === 'Escape') { keyEvent.stopPropagation(); closeMenu(); }
      });
      (options.menuHost || table.parentElement).appendChild(menu);
      menu.querySelector('button').focus();
    });
    footer.appendChild(h('button', { class: 'btn ghost mini', type: 'button', onclick: fit }, '自适应'));
    footer.appendChild(h('button', { class: 'btn ghost mini', type: 'button', onclick: reset }, '重置'));
    apply();
  }

  function cycleSort(state, key) {
    if (state.order !== key) {
      state.order = key;
      state.asc = true;
    } else if (state.asc) {
      state.asc = false;
    } else {
      state.order = '';
      state.asc = true;
    }
  }

  function sortRows(items, columns, order) {
    if (!order.order) return items;
    var column = null;
    columns.forEach(function (item) {
      if (item.key === order.order) column = item;
    });
    if (!column) return items;
    var sorted = items.slice();
    sorted.sort(function (left, right) {
      var av = left[column.key];
      var bv = right[column.key];
      if (column.bool) {
        av = av ? 1 : 0;
        bv = bv ? 1 : 0;
      }
      var aempty = av === '' || av === null || av === undefined;
      var bempty = bv === '' || bv === null || bv === undefined;
      if (aempty && bempty) return 0;
      if (aempty) return 1;
      if (bempty) return -1;
      var result;
      if (typeof av === 'number' && typeof bv === 'number') result = av - bv;
      else result = String(av).localeCompare(String(bv), 'zh-CN');
      return order.asc ? result : -result;
    });
    return sorted;
  }

  function renderMusicTracker(root) {
    renderTrackerPage(root, 'music');
  }

  function renderMediaTracker(root) {
    renderTrackerPage(root, 'media');
  }

  var trackerRenderGeneration = 0;
  function renderTrackerPage(root, kind) {
    var generation = ++trackerRenderGeneration;
    function currentTracker() { return root.isConnected && state.route === kind + '_tracker' && generation === trackerRenderGeneration; }
    var label = kind === 'music' ? '音乐账号' : '网媒账号';
    setLoading(root, '正在读取' + label + '与历史缓存…');
    api(kind === 'music' ? '/api/trackers/music' : '/api/trackers/media')
      .then(function (data) {
        if (!currentTracker()) return;
        root.replaceChildren();
        var platformSel = h('select', { class: 'select' });
        platformSel.appendChild(h('option', { value: '' }, '全部平台'));
        (data.platforms || []).forEach(function (item) {
          platformSel.appendChild(h('option', { value: item.key },
            item.name));
        });
        platformSel.value = state.trackers.platform || '';
        var grid = h('div', { class: 'account-grid' });

        function draw() {
          grid.replaceChildren();
          var rows = (data.accounts || []).filter(function (row) {
            return !state.trackers.platform
              || row.platform === state.trackers.platform;
          });
          if (!rows.length) {
            grid.appendChild(empty(state.trackers.platform
              ? '当前平台没有匹配账号，可切回「全部平台」查看。'
              : '尚未配置账号，暂时没有可展示的追踪记录。'));
            return;
          }
          rows.forEach(function (row) {
            grid.appendChild(buildAccountCard(row, kind, liveHistory, trackerUI));
          });
        }

        platformSel.addEventListener('change', function () {
          state.trackers.platform = platformSel.value;
          draw();
        });
        var refreshBtn = h('button', {
          class: 'btn', type: 'button'
        }, '刷新');
        refreshBtn.addEventListener('click', function () {
          renderTrackerPage(root, kind);
        });
        var groupSel = h('select', { class: 'select' },
          h('option', { value: '' }, '选择分组'));
        var exportBtn = h('button', {
          class: 'btn', type: 'button', disabled: true,
          title: '选择分组后导出该组全部账号的变化对比 PNG'
        }, '按组导出');
        api('/api/trackers/groups?kind=' + encodeURIComponent(kind))
          .then(function (result) {
            (result.groups || []).forEach(function (group) {
              groupSel.appendChild(h('option', { value: group.id },
                group.name + '（' + group.id + '）'));
            });
            if (!(result.groups || []).length) {
              groupSel.disabled = true;
              groupSel.firstChild.textContent = '暂无分组（顶栏账号配置）';
            }
          }).catch(function () {
            groupSel.disabled = true;
            groupSel.firstChild.textContent = '分组读取失败';
          });
        groupSel.addEventListener('change', function () {
          exportBtn.disabled = !groupSel.value;
        });
        exportBtn.addEventListener('click', function () {
          if (!groupSel.value) return;
          exportBtn.disabled = true;
          downloadPost('/api/trackers/group-export', {
            kind: kind, group_id: groupSel.value
          }, '分组变化对比.png').then(function () {
            toast('已导出分组变化对比图', 'success');
          }).catch(function (error) {
            toast('导出失败：' + error.message, 'error');
          }).then(function () {
            exportBtn.disabled = !groupSel.value;
          });
        });
        var collectBtn = h('button', {
          class: 'btn primary', type: 'button'
        }, '获取全部');
        var jobHost = h('div');
        var liveHost = h('div', { style: 'min-width:0' });
        var liveHistory, trackerUI, liveBusy = false;
        function syncTrackerActions() {
          if (!currentTracker()) return;
          var singleBusy = trackerUI && trackerUI.isBusy();
          collectBtn.disabled = liveBusy || singleBusy;
          collectBtn.textContent = liveBusy ? '采集中…' : '获取全部';
          refreshBtn.disabled = liveBusy; platformSel.disabled = liveBusy;
          grid.querySelectorAll('[data-tracker-single]').forEach(function (button) {
            button.disabled = liveBusy || singleBusy || button.dataset.bindingValid !== '1';
          });
          grid.querySelectorAll('[data-tracker-live]').forEach(function (button) { button.disabled = liveBusy || singleBusy; });
          if (liveHistory && liveHistory.allButton) liveHistory.allButton.disabled = liveBusy || singleBusy
            || !(data.accounts || []).some(function (row) { return row.platform === 'douyin'; });
        }
        collectBtn.addEventListener('click', function () {
          if (trackerUI && trackerUI.isBusy()) return;
          liveHistory.collectMetrics({ kind: kind, platform: platformSel.value, revision: data.revision });
        });
        root.appendChild(h('div', { class: 'toolbar' },
          refreshBtn, groupSel, exportBtn, collectBtn,
          h('span', { class: 'muted small' }, '平台'), platformSel,
          h('span', { class: 'spacer' }),
          h('span', { class: 'muted small' },
            '共 ' + fmtNumber(data.total) + ' 个账号；'
            + '「获取全部」按当前平台筛选采集；单账号可导出变化对比图，选分组可整组合成一张 PNG。')));
        var singleHost = h('div', { style: 'min-width:0' });
        root.appendChild(singleHost);
        root.appendChild(jobHost);
        root.appendChild(liveHost);
        root.appendChild(grid);
        trackerUI = window.createTrackerHistory({ page: root, host: singleHost,
          kind: kind, h: h, api: api, post: post, cycleSort: cycleSort, columnTools: columnTools,
          current: currentTracker, changed: syncTrackerActions,
          externalBusy: function () { return !!liveHistory && liveHistory.isBusy(); }
        });
        liveHistory = window.createTrackerLiveHistory(liveHost, {
          h: h, api: api, post: post, watchJob: watchJob,
          cycleSort: cycleSort, columnTools: columnTools
        }, {
          kind: kind, accounts: data.accounts || [], jobHost: jobHost,
          onBusyChange: function (busy) {
            liveBusy = busy;
            syncTrackerActions();
          },
          onMetricsDone: function (job) {
            var outcome = job.result || {};
            toast(outcome.summary || '采集已完成', outcome.failed ? 'warning' : 'success');
            renderTrackerPage(root, kind);
          }
        });
        if (liveHistory.allButton) collectBtn.after(liveHistory.allButton);
        draw();
        syncTrackerActions();
      }).catch(function (error) {
        if (!currentTracker()) return;
        setError(root, error, function () { renderTrackerPage(root, kind); });
      });
  }

  function buildAccountCard(row, kind, liveHistory, trackerUI) {
    row = Object.assign({}, row);
    ['name', 'platform_name', 'platform', 'group', 'last_time', 'history_error'].forEach(function (key) {
      row[key] = row[key] == null ? '' : trackerUI.text(row[key], key === 'history_error' ? 1500 : 128);
    });
    var historyHost = h('div', { style: 'margin-top:8px' });
    var historyBtn = h('button', {
      class: 'btn mini', type: 'button'
    }, '历史');
    historyBtn.addEventListener('click', function () {
      loadTrackerHistory(historyHost, kind, row, trackerUI);
    });
    var exportBtn = h('button', {
      class: 'btn mini', type: 'button', title: '导出最近两次变化对比 PNG'
    }, '导出图片');
    exportBtn.addEventListener('click', function () {
      exportBtn.disabled = true;
      downloadPost('/api/trackers/export', {
        kind: kind, name: row.name, platform: row.platform || ''
      }, (row.name || '账号') + '.png').then(function () {
        exportBtn.disabled = false;
        toast('已导出变化对比图', 'success');
      }).catch(function (error) {
        exportBtn.disabled = false;
        toast('导出失败：' + error.message, 'error');
      });
    });
    var liveButton = liveHistory ? liveHistory.makeButton(row) : null;
    if (liveButton) liveButton.dataset.trackerLive = '';
    var metrics = h('div', { class: 'metric-grid' });
    (Array.isArray(row.metrics) ? row.metrics.slice(0, 24) : []).forEach(function (metric) {
      if (!metric || typeof metric !== "object") return;
      metrics.appendChild(h('div', { class: 'metric' },
        h('div', { class: 'label' }, trackerUI.text(metric.label, 80)),
        h('div', { class: 'value', title: trackerUI.text(metric.value, 200) },
          trackerUI.text(metric.value, 200))));
    });
    return h('div', { class: 'card account-card' },
      h('div', { class: 'account-head' },
        h('div', { style: 'min-width:0' },
          h('div', { class: 'row-title' }, row.name),
          h('div', { class: 'muted small' },
            row.platform_name + (row.group ? ' · ' + row.group : ''))),
        h('div', { class: 'muted small', style: 'white-space:nowrap' },
          row.last_time ? '最近 ' + row.last_time
            : (row.records ? row.records + ' 条记录' : '暂无采集'))),
      metrics,
      row.history_state === 'unavailable' ? h('div', { class: 'error small' }, row.history_error || '历史缓存不可读，请刷新重试。') : null,
      h('div', { class: 'col-tools' }, historyBtn, exportBtn, liveButton, trackerUI.makeButton(row)),
      historyHost);
  }

  function loadTrackerHistory(host, kind, row, trackerUI) {
    trackerUI.history(host, row);
  }

  var fanGroupsRenderGeneration = 0;
  function renderFanGroups(root) {
    var generation = ++fanGroupsRenderGeneration;
    function currentFanGroups() { return state.route === 'fan_groups' && generation === fanGroupsRenderGeneration && root.isConnected; }
    setLoading(root, '正在读取 QQ 群订阅列表…');
    api('/api/fangroups').then(function (data) {
      if (!currentFanGroups()) return;
      root.replaceChildren();
      var fanCallbacks = {};
      var actions = window.FanGroupActions.mount(root, { h: h, post: post, watchJob: watchJob, downloadPost: downloadPost,
        state: state.fangroups, current: currentFanGroups, callbacks: fanCallbacks });
      function copyGroupText(value, label) {
        function fallbackCopy() {
          var previousFocus = document.activeElement;
          var field = h('textarea', { readonly: true, 'aria-hidden': 'true' });
          field.value = value;
          field.style.position = 'fixed';
          field.style.opacity = '0';
          document.body.appendChild(field);
          try {
            field.focus();
            field.select();
            if (!document.execCommand('copy')) throw new Error('copy unavailable');
          } finally {
            field.remove();
            if (previousFocus && previousFocus.isConnected) previousFocus.focus();
          }
        }
        var copied;
        try {
          copied = window.isSecureContext && navigator.clipboard
            && typeof navigator.clipboard.writeText === 'function'
            ? navigator.clipboard.writeText(value).catch(fallbackCopy)
            : Promise.resolve(fallbackCopy());
        } catch (_error) {
          copied = Promise.reject(_error);
        }
        Promise.resolve(copied).then(function () {
          toast('已复制' + label, 'success');
        }).catch(function () {
          toast('复制失败：浏览器无法访问剪贴板，请允许剪贴板访问后重试', 'error');
        });
      }
      function groupRowText(values) {
        return values.map(function (value) {
          return /[\t\r\n"]/.test(value) ? '"' + value.replace(/"/g, '""') + '"' : value;
        }).join('\t');
      }
      // Table state belongs to this page; shared sorting keeps three-state semantics.
      function groupTable(key, rows, columns, className, pageSize) {
        var sort = state.fangroups.tables[key] || { order: '', asc: true };
        state.fangroups.tables[key] = sort;
        var holder = h('div');
        var wrap = h('div', { class: 'table-wrap' });
        var table = h('table', { class: 'db-table fg-table ' + (className || '') });
        var controls = h('div', { class: 'toolbar fg-table-controls' });
        var resetWidths = columns.map(function (column) { return column.width || 100; });
        var currentWidths = resetWidths.slice();
        var page = 0, pageCount = Math.max(1, Math.ceil(rows.length / (pageSize || Math.max(1, rows.length))));
        var pageStatus = h('span', { class: 'muted small', role: 'status' });
        var previousPage = h('button', { class: 'btn mini', type: 'button' }, '上一页');
        var nextPage = h('button', { class: 'btn mini', type: 'button' }, '下一页');
        var headers = [];
        function sizeColumns(values) {
          var total = values.reduce(function (sum, value) { return sum + value; }, 0);
          headers.forEach(function (header, index) {
            header.style.width = (values[index] / total * 100) + '%';
          });
        }
        function fitColumns() {
          var canvas = document.createElement('canvas');
          var measure = canvas.getContext('2d');
          measure.font = getComputedStyle(table).font;
          var values = columns.map(function (column, index) {
            if (!column.key) return resetWidths[index];
            var longest = measure.measureText(column.label).width;
            rows.forEach(function (row) {
              var value = row[column.key];
              longest = Math.max(longest, measure.measureText(value == null ? '' : String(value)).width);
            });
            return Math.max(48, Math.min(280, longest + 24));
          });
          currentWidths = values;
          sizeColumns(currentWidths);
        }
        function drawTable() {
          var head = h('tr');
          headers = [];
          columns.forEach(function (column) {
            var active = !!column.key && sort.order === column.key;
            var header = h('th', {
              class: (column.extra ? 'fg-extra ' : '')
                + (column.numeric ? 'num ' : '') + (column.key ? 'sortable' : ''),
              'data-key': column.key || '',
              title: column.label,
              'aria-sort': active ? (sort.asc ? 'ascending' : 'descending') : 'none'
            }, column.label + (active ? (sort.asc ? ' ↑' : ' ↓') : ''));
            if (column.key) {
              header.tabIndex = 0;
              function changeSort() { cycleSort(sort, column.key); page = 0; drawTable(); }
              header.addEventListener('click', changeSort);
              header.addEventListener('keydown', function (event) {
                if (event.key === 'Enter' || event.key === ' ') {
                  event.preventDefault(); changeSort();
                }
              });
            }
            headers.push(header);
            head.appendChild(header);
          });
          var body = h('tbody');
          var sortableRows = rows.filter(function (row) {
            var value = row[sort.order];
            return value !== '' && value !== null && value !== undefined;
          });
          var emptyRows = rows.filter(function (row) {
            var value = row[sort.order];
            return value === '' || value === null || value === undefined;
          });
          var ordered = sortRows(sortableRows, columns, sort).concat(emptyRows);
          if (pageSize) ordered = ordered.slice(page * pageSize, (page + 1) * pageSize);
          ordered.forEach(function (row) {
            var tr = h('tr');
            var copyValues = [];
            columns.forEach(function (column) {
              var value = column.key ? row[column.key] : null;
              var cell = h('td', {
                class: (column.extra ? 'fg-extra ' : '') + (column.numeric ? 'num' : ''),
                title: column.key && value != null ? String(value) : null
              }, column.render ? column.render(row) : (value == null || value === '' ? '-' : value));
              if (column.key) {
                cell.dataset.copyValue = column.key === 'url' && value ? String(value) : cell.textContent;
                copyValues.push(cell.dataset.copyValue);
              }
              tr.appendChild(cell);
            });
            tr.dataset.copyRow = groupRowText(copyValues);
            body.appendChild(tr);
          });
          table.replaceChildren(h('thead', null, head), body);
          sizeColumns(currentWidths);
          pageStatus.textContent = '第 ' + (page + 1) + ' / ' + pageCount + ' 页 · 共 ' + rows.length + ' 条';
          previousPage.disabled = page === 0; nextPage.disabled = page + 1 >= pageCount;
        }
        if (pageSize) {
          previousPage.addEventListener('click', function () { if (page > 0) { page -= 1; drawTable(); } });
          nextPage.addEventListener('click', function () { if (page + 1 < pageCount) { page += 1; drawTable(); } });
          controls.appendChild(previousPage); controls.appendChild(pageStatus); controls.appendChild(nextPage);
        }
        controls.appendChild(h('span', { class: 'grow' }));
        controls.appendChild(h('button', { class: 'btn mini', type: 'button', onclick: fitColumns }, '自适应'));
        controls.appendChild(h('button', { class: 'btn mini', type: 'button', onclick: function () {
          currentWidths = resetWidths.slice(); sizeColumns(currentWidths);
        } }, '重置'));
        table.addEventListener('contextmenu', function (event) {
          var header = event.target.closest('th');
          var cell = event.target.closest('td');
          if (!header && !cell) return;
          event.preventDefault();
          var previous = holder.querySelector('.fg-column-menu');
          if (previous) previous.remove();
          var menu = h('div', { class: 'fg-column-menu', role: 'menu' });
          var actions = header ? [['列宽自适应', fitColumns], ['重置列宽', function () {
            currentWidths = resetWidths.slice(); sizeColumns(currentWidths);
          }]] : [
            ['复制单元格', function () { copyGroupText(cell.dataset.copyValue, '单元格'); },
              cell.dataset.copyValue === undefined],
            ['复制整行', function () { copyGroupText(cell.parentElement.dataset.copyRow, '整行'); }]
          ];
          actions
            .forEach(function (action) {
              menu.appendChild(h('button', {
                class: 'btn', type: 'button', role: 'menuitem',
                disabled: !!action[2],
                onclick: function () { action[1](); menu.remove(); }
              }, action[0]));
            });
          menu.style.left = Math.max(8, Math.min(event.clientX, innerWidth - 180)) + 'px';
          menu.style.top = Math.max(8, Math.min(event.clientY, innerHeight - 90)) + 'px';
          holder.appendChild(menu);
          menu.querySelector('button:not(:disabled)').focus();
          menu.addEventListener('keydown', function (keyEvent) {
            if (keyEvent.key === 'Escape') menu.remove();
          });
          menu.addEventListener('focusout', function (focusEvent) {
            if (!menu.contains(focusEvent.relatedTarget)) setTimeout(function () {
              if (menu.isConnected && !menu.contains(document.activeElement)) menu.remove();
            }, 0);
          });
        });
        wrap.appendChild(table);
        holder.appendChild(wrap);
        holder.appendChild(controls);
        drawTable();
        return holder;
      }
      var QUERY_PLATFORMS = {
        douyin: ['抖音', 'https://www.douyin.com/user/... 或 sec_uid'],
        weibo: ['微博', 'https://weibo.com/u/3056354293 或 UID'],
        bilibili: ['B站', 'https://space.bilibili.com/1467772 或 UID']
      };
      var platformSel = h('select', { class: 'select' },
        Object.keys(QUERY_PLATFORMS).map(function (key) {
          return h('option', { value: key }, QUERY_PLATFORMS[key][0]);
        }));
      var queryInput = h('input', {
        class: 'input grow', placeholder: QUERY_PLATFORMS.douyin[1]
      });
      var platformQueryBtn = h('button', { class: 'btn primary', type: 'button' },
        '查询粉丝群');
      var queryHost = h('div', { style: 'margin-top:8px' });
      var queryJobHost = h('div');
      var publicExport = h('button', { class: 'btn', type: 'button' }, '导出本次粉丝群 Excel');
      var publicHistoryButton = h('button', { class: 'btn', type: 'button' }, '查看历史');
      var historyRange = h('select', { class: 'select', 'aria-label': '历史时间范围', style: 'max-width:100%;min-width:0' },
        h('option', { value: 'all' }, '全部已保存'), h('option', { value: '7' }, '最近7天'),
        h('option', { value: '30' }, '最近30天'), h('option', { value: '90' }, '最近90天'));
      var historyLimit = h('select', { class: 'select', 'aria-label': '历史读取数量', style: 'max-width:100%;min-width:0' },
        [20, 50, 100, 200].map(function (count) { return h('option', { value: String(count) }, '最近' + count + '次'); }));
      historyLimit.value = '200';
      var publicHistoryHost = h('div', { style: 'margin-top:12px;min-width:0', 'aria-live': 'polite' });
      var historyStyles = h('style', null, '@media(max-width:760px){.fg-public-history-detail .fg-extra{display:none}.fg-history-overview th,.fg-history-overview td,.fg-public-history-detail th,.fg-public-history-detail td{padding:6px 4px}}');
      var historySelector = h('select', { class: 'select', 'aria-label': '历史群筛选', style: 'max-width:100%;min-width:0;flex:1 1 160px' });
      var historyRefresh = h('button', { class: 'btn', type: 'button' }, '刷新历史');
      var historyReadHint = h('span', { class: 'muted small' });
      var historyMore = h('details', { style: 'max-width:100%' }, h('summary', { style: 'cursor:pointer' }, '更多'),
        h('div', { class: 'toolbar', style: 'margin:8px 0 0' },
          h('label', { class: 'small' }, '读取数量 ', historyLimit), historyReadHint));
      var historyToolbar = h('div', { class: 'toolbar' }, historySelector, historyRefresh, historyMore);
      var historyHeading = h('div', { class: 'row-title', style: 'margin-bottom:8px' });
      var historySummary = h('div', { class: 'muted small', style: 'margin-bottom:12px;overflow-wrap:anywhere' });
      var historyContent = h('div', { style: 'min-width:0' });
      var publicHistorySequence = 0, publicHistoryBusy = false, publicHistoryData = null;
      var historyOwner = '', historyPlatform = '', historyLoadedLimit = 200;
      function clearPublicHistory() {
        publicHistorySequence += 1; publicHistoryBusy = false; publicHistoryData = null;
        historyOwner = ''; publicHistoryHost.replaceChildren(); actions.sync();
      }
      function historyTime(value) {
        var parts = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})$/.exec(value || '');
        if (!parts) return NaN;
        // Saved timestamps have no zone. Preserve their displayed wall-clock order across DST changes.
        var time = new Date(0);
        time.setUTCFullYear(Number(parts[1]), Number(parts[2]) - 1, Number(parts[3]));
        time.setUTCHours(Number(parts[4]), Number(parts[5]), Number(parts[6]), 0);
        return time.getUTCFullYear() === Number(parts[1]) && time.getUTCMonth() === Number(parts[2]) - 1
          && time.getUTCDate() === Number(parts[3]) && time.getUTCHours() === Number(parts[4])
          && time.getUTCMinutes() === Number(parts[5]) && time.getUTCSeconds() === Number(parts[6]) ? time.getTime() : NaN;
      }
      function historyCountCell(row) {
        if (row.ambiguous) return h('span', { title: '同秒有多份快照，无法确认最新一份' }, '不确定');
        if (row.member_count == null) return '-';
        var text = fmtNumber(row.member_count);
        if (row.change > 0) return h('span', { class: 'delta-up' }, text + ' ↑' + fmtNumber(row.change));
        if (row.change < 0) return h('span', { class: 'delta-down' }, text + ' ↓' + fmtNumber(-row.change));
        return text;
      }
      function historyObservationKey(row) { return row.group_id + '\u0000' + row.fetched_at; }

      function drawPublicHistory(focusDetail) {
        if (!publicHistoryData) return;
        var result = publicHistoryData, records = result.records || [], now = Date.now();
        var days = Number(historyRange.value), startDate = new Date(now), endDate = new Date(now);
        startDate.setHours(0, 0, 0, 0); startDate.setDate(startDate.getDate() - (days || 1) + 1);
        endDate.setHours(0, 0, 0, 0); endDate.setDate(endDate.getDate() + 1);
        var cutoff = Date.UTC(startDate.getFullYear(), startDate.getMonth(), startDate.getDate());
        var upperTime = Date.UTC(endDate.getFullYear(), endDate.getMonth(), endDate.getDate());
        var filtered = records.filter(function (row) {
          if (historyRange.value === 'all') return true;
          var time = historyTime(row.fetched_at); return time >= cutoff && time < upperTime;
        });
        var seenTimes = new Map(), ambiguousTimes = new Set();
        records.forEach(function (row) {
          var groupsAtTime = seenTimes.get(row.fetched_at);
          if (!groupsAtTime) { groupsAtTime = new Set(); seenTimes.set(row.fetched_at, groupsAtTime); }
          if (groupsAtTime.has(row.group_id)) ambiguousTimes.add(historyObservationKey(row));
          groupsAtTime.add(row.group_id);
        });
        var dates = records.map(function (row) { return row.fetched_at; }).sort();
        historySummary.textContent = QUERY_PLATFORMS[historyPlatform][0] + ' · 已加载 ' + (result.snapshot_count || 0) + ' 份快照'
          + (dates.length ? ' · ' + dates[0] + ' 至 ' + dates[dates.length - 1] : '')
          + '。时间按本机日期筛选，仅作用于本次载入的最近 ' + historyLoadedLimit + ' 份；'
          + (result.truncated ? '更早快照未载入。' : '不会补读更早记录。');
        historySummary.title = '当前账号：' + historyOwner;
        historyHeading.textContent = QUERY_PLATFORMS[historyPlatform][0] + ' · 粉丝群历史';
        historyHeading.title = '当前账号：' + historyOwner;
        historyReadHint.textContent = Number(historyLimit.value) === historyLoadedLimit ? '修改后点“刷新历史”读取' : '读取数量已修改，点“刷新历史”生效';
        var byGroup = new Map();
        filtered.forEach(function (row) { if (!byGroup.has(row.group_id)) byGroup.set(row.group_id, []); byGroup.get(row.group_id).push(row); });
        var overview = Array.from(byGroup.entries()).map(function (entry) {
          var rows = entry[1].slice().sort(function (left, right) { return String(right.fetched_at).localeCompare(String(left.fetched_at)); });
          var latest = rows[0], ambiguous = ambiguousTimes.has(historyObservationKey(latest));
          var group = (result.groups || []).find(function (item) { return item.group_id === entry[0]; });
          return { group_id: entry[0], name: group && group.name || latest.name || entry[0], fetched_at: latest.fetched_at,
            member_count: ambiguous ? null : latest.member_count, change: ambiguous ? null : latest.change, ambiguous: ambiguous, rows: rows };
        });
        historySummary.textContent = overview.length + ' 个群 · ' + overview.filter(function (row) { return row.change > 0; }).length
          + ' 个增长 · ' + overview.filter(function (row) { return row.change < 0; }).length + ' 个减少。' + historySummary.textContent;
        var selected = historySelector.value;
        if (selected) filtered = filtered.filter(function (row) { return row.group_id === selected; });
        if (!filtered.length) {
          historyContent.replaceChildren(empty(records.length ? '当前时间范围没有历史记录，可切换为“全部已保存”。'
            : result.snapshot_count > 0 ? '已保存记录中没有粉丝群资料；可重新查询粉丝群后查看。' : '暂无本地历史快照；查看历史不会联网查询或保存。'));
          return;
        }
        if (!selected) {
          historyContent.replaceChildren(groupTable('public-history-overview', overview, [
            { key: 'name', label: '群名', width: 160, render: function (row) {
              return h('button', { class: 'btn mini', type: 'button', title: '查看「' + row.name + '」明细',
                style: 'max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:left',
                onclick: function () { historySelector.value = row.group_id; drawPublicHistory(true); } }, row.name);
            } },
            { key: 'member_count', label: '最新人数', numeric: true, width: 110, render: historyCountCell },
            { key: 'fetched_at', label: '最近采集', width: 130, render: function (row) { return h('div', null, row.fetched_at.slice(0, 10), h('div', { class: 'muted small' }, row.fetched_at.slice(11))); } }
          ], 'fg-history-overview', 200));
          return;
        }
        var group = (result.groups || []).find(function (item) { return item.group_id === selected; });
        var back = h('button', { class: 'btn mini', type: 'button', onclick: function () { historySelector.value = ''; drawPublicHistory(); historySelector.focus(); } }, '返回全部群');
        var title = h('div', { class: 'row-title', tabindex: '-1', style: 'overflow-wrap:anywhere;min-width:0', title: '群ID：' + selected }, group && group.name || selected);
        var columns = [
          { key: 'fetched_at', label: '采集时间', width: 150, render: function (row) { return h('div', null, row.fetched_at.slice(0, 10), h('div', { class: 'muted small' }, row.fetched_at.slice(11))); } },
          { key: 'member_count', label: '人数', numeric: true, width: 100, render: historyCountCell }
        ];
        if (filtered.some(function (row) { return row.member_limit != null; })) columns.push({ key: 'member_limit', label: '上限', numeric: true, extra: true, width: 70 });
        columns.push({ key: 'name', label: '当次群名', extra: true, width: 150 }, { key: 'entry_limit', label: '进群条件', extra: true, width: 150 });
        historyContent.replaceChildren(h('div', { class: 'toolbar' }, back, title),

          groupTable('public-history-detail', filtered, columns, 'fg-public-history-detail', 200));
        if (focusDetail) title.focus();
      }
      function readPublicHistory(groupId, ownerText) {
        if (publicHistoryBusy || actions.busy() || !currentFanGroups()) return;
        var limit = Number(historyLimit.value), text = ownerText || queryInput.value.trim();
        if (!text) { toast('请粘贴主页链接或输入 UID', 'warning'); return; }
        if ([20, 50, 100, 200].indexOf(limit) < 0) { toast('请选择可用的历史读取数量', 'warning'); return; }
        var sequence = ++publicHistorySequence, platform = platformSel.value;
        publicHistoryBusy = true; actions.sync();
        publicHistoryHost.replaceChildren(historyStyles, historyHeading, historyToolbar, historySummary, historyContent);
        historyHeading.textContent = QUERY_PLATFORMS[platform][0] + ' · 粉丝群历史';
        historySummary.textContent = ''; historyReadHint.textContent = '读取中…';
        setLoading(historyContent, '正在读取本地历史…');
        api('/api/fangroups/public-history?platform=' + encodeURIComponent(platform)
          + '&text=' + encodeURIComponent(text) + '&limit=' + limit).then(function (result) {
          if (!currentFanGroups() || sequence !== publicHistorySequence) return;
          publicHistoryData = result; historyOwner = text; historyPlatform = platform; historyLoadedLimit = limit;
          historySelector.replaceChildren(h('option', { value: '' }, '全部群'));
          (result.groups || []).forEach(function (row) { historySelector.appendChild(h('option', { value: row.group_id }, row.name || row.group_id)); });
          if (groupId && (result.groups || []).some(function (row) { return row.group_id === groupId; })) historySelector.value = groupId;
          drawPublicHistory(!!groupId);
        }).catch(function (error) {
          if (currentFanGroups() && sequence === publicHistorySequence) {
            publicHistoryData = null; historyOwner = text; historyReadHint.textContent = '可减少读取数量后刷新';
            setError(historyContent, error, function () { readPublicHistory(groupId, text); });
            historyContent.appendChild(h('div', { class: 'muted small', style: 'margin-top:8px' },
              '可在“更多”减少读取数量后刷新；快照校验失败时会拒绝读取并保留原文件。'));
          }
        }).finally(function () {
          if (currentFanGroups() && sequence === publicHistorySequence) { publicHistoryBusy = false; actions.sync(); }
        });
      }
      actions.register(publicHistoryButton, function () { return publicHistoryBusy; });
      actions.register(historyLimit, function () { return publicHistoryBusy; });
      actions.register(historyRange, function () { return publicHistoryBusy; });
      actions.register(historySelector, function () { return publicHistoryBusy; });
      actions.register(historyRefresh, function () { return publicHistoryBusy; });
      historySelector.addEventListener('change', function () { drawPublicHistory(!!historySelector.value); });
      historyRange.addEventListener('change', function () { drawPublicHistory(); });
      historyLimit.addEventListener('change', function () { historyReadHint.textContent = '读取数量已修改，点“刷新历史”生效'; });
      historyRefresh.addEventListener('click', function () { readPublicHistory(historySelector.value, historyOwner); });
      publicHistoryButton.addEventListener('click', function () { readPublicHistory(); });
      platformSel.value = state.fangroups.publicPlatform || 'douyin'; queryInput.value = state.fangroups.publicText || '';
      queryInput.placeholder = QUERY_PLATFORMS[platformSel.value][1];
      queryInput.addEventListener('input', function () { state.fangroups.publicText = queryInput.value; clearPublicHistory(); });
      actions.register(platformSel); actions.register(queryInput); actions.register(platformQueryBtn);
      actions.register(publicExport, function () { var result = state.fangroups.publicResult;
        return !result || !/^[a-f0-9]{32}$/.test(result.result_id || '') || Date.now() >= Number(result.expires || 0); });
      publicExport.addEventListener('click', function () { var result = state.fangroups.publicResult;
        if (!result || Date.now() >= result.expires) { toast('本次结果已过期，请重新查询', 'info'); return; }
        actions.download('/api/fangroups/export', { result_id: result.result_id }, '粉丝群结果.xlsx'); });
      platformSel.addEventListener('change', function () {
        queryInput.placeholder = QUERY_PLATFORMS[platformSel.value][1];
        clearPublicHistory();
        state.fangroups.publicPlatform = platformSel.value; state.fangroups.publicResult = null; queryHost.replaceChildren(); actions.sync();
      });
      function displayPublic(job) {
        if (!currentFanGroups()) return;
        var outcome = job.result || {}, groups = outcome.groups || [];
        if (outcome.result_id) {
          if (!outcome.expires) outcome.expires = Date.now() + Number(outcome.result_expires_in || 0) * 1000;
          state.fangroups.publicResult = outcome;
        }
        if (!groups.length) { queryHost.replaceChildren(empty(job.status === 'error' ? '查询未完成，未取得可用结果。' : '本次没有返回公开粉丝群。')); actions.sync(); return; }
        var rows = groups.map(function (row) {
          var item = Object.assign({}, row); item.change_text = row.change === null ? '新群' : typeof row.change === 'number' ? (row.change > 0 ? '+' : '') + row.change : '-'; return item;
        });
        queryHost.replaceChildren(h('div', { class: 'muted small', style: 'margin-bottom:6px;overflow-wrap:anywhere' },
          (outcome.platform_label || '') + ' ' + (outcome.owner_id || '') + ' · ' + rows.length + ' 个群'
          + (outcome.previous_at ? ' · 较 ' + outcome.previous_at : '') + ' · 本次结果最多保留 1 小时'),
          groupTable('public', rows, [
            { key: 'name', label: '群名', width: 180 }, { key: 'group_id', label: '群ID', extra: true, width: 150 },
            { key: 'group_no', label: '群号', extra: true },
            { key: 'members', label: '人数', numeric: true, width: 70, render: function (row) { return row.member_text || (row.members == null ? '-' : row.members); } },
            { key: 'delta', label: '变化', numeric: true, width: 65, render: function (row) { return row.change_text; } },
            { key: 'tags', label: '标签', extra: true },
            { key: 'url', label: '链接', width: 70, render: function (row) { return row.url ? h('a', { href: row.url, target: '_blank', rel: 'noopener noreferrer' }, '打开') : '-'; } },
            { key: '', label: '操作', width: 75, render: function (row) {
              return h('button', { class: 'btn mini', type: 'button', onclick: function () { readPublicHistory(row.group_id, outcome.owner_id); } }, '历史');
            } }
          ], 'fg-query-table'));
        actions.sync();
      }
      fanCallbacks.public = displayPublic;
      platformQueryBtn.addEventListener('click', function () {
        if (actions.busy() || !currentFanGroups()) return;
        if (!queryInput.value.trim()) { toast('请粘贴主页链接或输入 UID', 'warning'); return; }
        state.fangroups.publicPlatform = platformSel.value; state.fangroups.publicText = queryInput.value;
        actions.run('public', '/api/fangroups/query', { platform: platformSel.value, text: queryInput.value.trim() });
      });
      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title' }, '查询粉丝群'),
        h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' },
          h('span', { class: 'muted small' }, '平台'), platformSel,
          queryInput, platformQueryBtn, publicExport, publicHistoryButton,
          h('span', { class: 'muted small' }, '时间范围'), historyRange),
        h('div', { class: 'muted small', style: 'margin-top:6px' },
          '支持抖音 / 微博 / B站；B站网页端只能列出当前账号'
          + '已加入的应援团。查询会保存快照并加入定时快照名单。'),
        queryHost, queryJobHost, publicHistoryHost));
      var groups = data.groups || [];
      var tableHost = h('div');
      var profileHost = h('div', { class: 'fg-profile-host' });
      var profileView = null;
      var historyHost = h('div', { style: 'margin-top:12px' });
      var refreshListBtn = h('button', {
        class: 'btn', type: 'button'
      }, '刷新列表');
      refreshListBtn.addEventListener('click', function () { if (!actions.busy()) renderFanGroups(root); });
      actions.register(refreshListBtn);
      var qqRefreshBtn = h('button', { class: 'btn', type: 'button' }, '刷新全部');
      var qqRefreshJobHost = h('div');
      actions.register(qqRefreshBtn, function () { return !groups.some(function (row) { return row.subscribed; }); });
      var qqRefreshErrorsHost = h('div', { class: 'fg-qq-result' });

      function updateQqGroup(row) {
        var index = groups.findIndex(function (item) { return item.no === row.no; });
        if (index < 0) groups.push(row);
        else groups[index] = Object.assign({}, groups[index], row);
      }

      function displayRefresh(job) {
        var outcome = job && job.result || {};
        (outcome.results || []).forEach(updateQqGroup);
        draw();
        var failures = outcome.errors || [];
        var partial = outcome.cancelled || failures.length;
        toast(outcome.summary || (partial ? '刷新未全部完成' : '已刷新群人数'),
          failures.length ? 'warning' : (outcome.cancelled ? 'info' : 'success'));
        if (partial) {
          var rows = failures.map(function (item) {
            return { name: item.name || '-', error: item.error || '刷新失败' };
          });
          if (outcome.cancelled) {
            rows.unshift({ name: '任务状态', error: '已取消，已完成项目保留' });
          }
          qqRefreshErrorsHost.replaceChildren(groupTable('refreshErrors', rows, [
            { key: 'name', label: '群名', width: 150 },
            { key: 'error', label: '结果', width: 240 }
          ], 'fg-refresh-errors-table'));
        } else {
          qqRefreshErrorsHost.replaceChildren();
        }
      }

      fanCallbacks.unsubscribe = function (job) {
        var outcome = job.result || {};
        var sourceRow = groups.find(function (item) { return item.no === outcome.request_no; });
        if (sourceRow) { sourceRow.subscribed = false; sourceRow.source = '未订阅'; }
        data.subscribed_count = groups.filter(function (item) { return item.subscribed; }).length;
        qqRefreshErrorsHost.replaceChildren(); draw();
      };
      fanCallbacks.refresh = displayRefresh;
      fanCallbacks.batch = function (job) {
        ((job.result || {}).results || []).forEach(updateQqGroup);
        data.subscribed_count = groups.filter(function (row) { return row.subscribed; }).length; draw();
      };
      qqRefreshBtn.addEventListener('click', function () { actions.run('refresh', '/api/tools/fangroups/qq/refresh', {}); });

      function openProfile(row, editing) {
        if (actions.busy() || !currentFanGroups() || profileView) return;
        var dialog = h('dialog', { class: 'card fg-profile', 'aria-label': editing ? '编辑订阅' : '群资料' });
        var title = h('div', { class: 'row-title' }, row.name + ' · ' + row.no);
        var body = h('div', { class: 'fg-profile-fields' });
        var note = h('div', { class: 'muted small', role: 'status' }, '正在读取已有资料…');
        var jobHost = h('div', { class: 'fg-profile-job' });
        var close = h('button', { class: 'btn', type: 'button', 'data-fg-action': 'close' }, editing ? '取消' : '关闭');
        var submit = h('button', { class: 'btn primary', type: 'button', disabled: true }, editing ? '保存' : '刷新资料');
        var field = editing ? h('input', { class: 'input grow', type: 'password', autocomplete: 'new-password',
          'aria-label': '新订阅来源', placeholder: '该群完整资料分享链接，或原群号（需登录）', required: true }) : null;
        var revision = '';
        function active() { return currentFanGroups() && profileView === view && dialog.open; }
        function dismiss(force) {
          if (!force && (actions.busy() || (field && field.value && !window.confirm('放弃未保存的新来源？')))) return;
          if (field) field.value = '';
          dialog.close(); dialog.remove(); profileView = null;
        }
        function show(info, fresh) {
          if (!info || info.no !== row.no) throw new Error('群号不一致，请刷新列表');
          var source = { share: '分享链接', login: '登录查询' }[info.source] || '未订阅';
          title.textContent = info.name + ' · ' + info.no;
          revision = info.revision || '';
          var limit = info.limit;
          if (limit == null && info.last_limit != null) limit = info.last_limit + '（历史记录：' + info.limit_at + '）';
          var fields = editing ? [['当前来源', source]] : [['群号', info.no], ['人数', info.members], ['人数上限', limit],
            ['建群时间', info.created], ['群标签', info.tags], ['来源', source], [fresh ? '查询时间' : '最近记录', info.updated], ['群简介', info.notice]];
          body.replaceChildren();
          fields.forEach(function (pair) {
            body.appendChild(h('span', { class: 'muted' }, pair[0]));
            body.appendChild(h('span', null, pair[1] == null || pair[1] === '' ? '暂无资料' : pair[1]));
          });
          submit.disabled = !info.source || !revision;
          note.textContent = !info.source ? '未订阅，仅展示已有资料。' : (editing ? '只替换此群的查询来源，保留群名和人数历史。' :
            (fresh ? '已刷新群资料，未新增人数记录。' : '当前显示本地记录，刷新资料不会新增人数记录。'));
          if (field) { field.disabled = submit.disabled; if (!field.disabled) field.focus(); }
        }
        function failed(message) {
          if (!active()) return;
          note.textContent = message;
          submit.disabled = !revision;
          if (field) { field.disabled = !revision; field.focus(); }
        }
        var view = profileView = { no: row.no, show: show, fail: failed, close: dismiss };
        dialog.addEventListener('cancel', function (event) { event.preventDefault(); dismiss(false); });
        close.addEventListener('click', function () { dismiss(false); });
        submit.addEventListener('click', function () {
          if (!active() || actions.busy() || !revision) return;
          var payload = { no: row.no }, kind = editing ? 'edit' : 'profile';
          if (editing) {
            if (!field.value.trim()) { failed('请输入该群的新来源'); return; }
            if (!window.confirm('确认更换群 ' + row.no + ' 的订阅来源？已有历史保留。')) return;
            payload.value = field.value.trim(); payload.revision = revision; payload.confirmed = true;
            field.disabled = true;
          }
          submit.disabled = true;
          note.textContent = '正在核对群资料…';
          actions.run(kind, '/api/fangroups/qq/' + kind, payload);
        });
        dialog.appendChild(title); dialog.appendChild(body);
        if (field) dialog.appendChild(h('label', { class: 'toolbar' }, '新来源 *', field));
        dialog.appendChild(note); dialog.appendChild(jobHost);
        dialog.appendChild(h('div', { class: 'toolbar', style: 'justify-content:flex-end' }, close, submit));
        profileHost.replaceChildren(dialog); dialog.showModal();
        api('/api/fangroups/qq/profile?no=' + encodeURIComponent(row.no)).then(function (info) {
          if (active()) show(info, false);
        }).catch(function (error) { failed(error.message); });
      }
      fanCallbacks.failure = function (kind, message) {
        if (profileView && (kind === 'profile' || kind === 'edit')) profileView.fail(message);
      };
      fanCallbacks.profile = fanCallbacks.edit = function (job) {
        var jobHost = profileHost.querySelector('.fg-profile-job');
        if (jobHost) jobHost.replaceChildren();
        var result = job.result;
        if (!result || !result.no || (profileView && profileView.no !== result.no)) {
          if (profileView) profileView.fail(job.status === 'cancelled' ? '已取消' :
            ((result && result.summary) || job.error || '未取得结果，请刷新列表核对'));
          return;
        }
        if (state.fangroups.lastActionKind === 'edit') {
          if (profileView) profileView.close(true);
          var item = groups.find(function (row) { return row.no === result.no; });
          if (item) item.source = result.source === 'share' ? '分享链接' : '群号';
          draw(); toast('已更换群 ' + result.no + ' 的订阅来源，人数历史已保留', 'success');
        } else if (profileView) profileView.show(result, true);
      };

      function draw() {
        var subscribedGroups = groups.filter(function (row) { return row.subscribed; });
        qqRefreshBtn.disabled = actions.busy() || subscribedGroups.length === 0;
        if (!subscribedGroups.length) {
          qqRefreshBtn.title = '请先查询并订阅 QQ 群';
        } else {
          qqRefreshBtn.removeAttribute('title');
        }
        if (!groups.length) {
          tableHost.replaceChildren(empty(
            '暂无已订阅 QQ 群，可粘贴完整群资料分享链接（免登录）或群号（需登录）订阅。'));
          return;
        }
        var tableRows = groups.map(function (row) {
          var item = Object.assign({}, row);
          item.change_value = row.delta;
          item.source = row.subscribed ? row.source : '未订阅';
          return item;
        });
        var card = h('div', { class: 'card fg-qq-card' },
          h('div', { class: 'fg-table-heading' },
            h('div', { class: 'row-title' }, 'QQ群订阅列表'),
            h('span', { class: 'muted small' },
              '共 ' + fmtNumber(groups.length) + ' 个群 · 已订阅 '
              + fmtNumber(data.subscribed_count || 0) + ' 个')));
        card.appendChild(groupTable('qq', tableRows, [
            { key: '', label: '', width: 48,
              render: function (row) {
                var fallback = h('span', {
                  class: 'fg-avatar fg-avatar-fallback'
                }, (row.name || '?').slice(0, 1));
                if (!row.has_avatar) return fallback;
                var avatar = h('img', {
                  class: 'fg-avatar', alt: '',
                  src: '/api/fangroups/avatar?no=' + encodeURIComponent(row.no)
                    + '&token=' + encodeURIComponent(token)
                });
                avatar.addEventListener('error', function () { avatar.replaceWith(fallback); });
                return avatar;
              } },
            { key: 'name', label: '群名', width: 150 },
            { key: 'no', label: '群号', extra: true, width: 90 },
            { key: 'members', label: '人数', numeric: true, width: 80,
              render: function (row) { return row.members == null ? '-' : fmtNumber(row.members); } },
            { key: 'change_value', label: '变化', numeric: true, extra: true, width: 70,
              render: function (row) {
                var change = row.change || '-';
                var kind = typeof row.change_value === 'number'
                  ? (row.change_value > 0 ? 'delta-up'
                    : (row.change_value < 0 ? 'delta-down' : '')) : '';
                return h('span', { class: kind }, change);
              } },
            { key: 'status', label: '状态', extra: true, width: 150 },
            { key: 'source', label: '来源', extra: true, width: 90 },
            { key: '', label: '操作', width: 245,
              render: function (row) {
                var rowActions = h('div', { class: 'fg-row-actions' });
                function profileButton(label, editing) {
                  return h('button', { class: 'btn mini', type: 'button', 'data-fg-action': label,
                    disabled: actions.busy(), title: label + '：' + row.name,
                    onclick: function () { openProfile(row, editing); } }, label);
                }
                rowActions.appendChild(profileButton('资料', false));
                if (row.subscribed) rowActions.appendChild(profileButton('编辑', true));
                var active = state.fangroups.open === row.no;
                rowActions.appendChild(h('button', {
                  class: 'btn mini', type: 'button',
                  onclick: function () {
                    if (active) {
                      state.fangroups.open = '';
                      historyHost.replaceChildren();
                    } else {
                      state.fangroups.open = row.no;
                      loadHistory(row);
                    }
                    draw();
                  }
                }, active ? '收起' : '历史'));
                if (!row.subscribed) {
                  rowActions.appendChild(h('span', { class: 'muted small' }, '未订阅'));
                  return rowActions;
                }
                var button = h('button', {
                  class: 'btn mini danger', type: 'button',
                  'aria-label': '取消订阅',
                  title: '取消「' + (row.name || row.no) + '」订阅；保留人数历史和头像'
                }, '取消订阅');
                button.dataset.fgAction = 'unsubscribe';
                button.disabled = actions.busy();
                button.addEventListener('click', function () {
                  if (actions.busy() || !currentFanGroups()) return;
                  if (!window.confirm('取消订阅「' + (row.name || row.no)
                    + '」？\n\n将停止后续刷新人数，已有历史和头像保留。')) return;
                  actions.request('unsubscribe', '/api/tools/fangroups/qq/remove', { no: row.no, confirmed: true });
                });
                rowActions.appendChild(button);
                return rowActions;
              } }
          ], 'fg-qq-table'));
        tableHost.replaceChildren(card);
        if (!subscribedGroups.length) {
          card.insertBefore(h('div', { class: 'muted small fg-no-subscriptions' },
            '当前没有已订阅的群。查询并订阅后可刷新人数。'), card.children[1]);
        }
        if (state.fangroups.open && !groups.some(function (row) { return row.no === state.fangroups.open; })) {
          state.fangroups.open = '';
          historyHost.replaceChildren();
        }
      }

      function loadHistory(row) {
        setLoading(historyHost, '正在读取人数历史…');
        api('/api/fangroups/history?no=' + encodeURIComponent(row.no)
          + '&limit=200')
          .then(function (result) {
            if (!currentFanGroups() || state.fangroups.open !== row.no) return;
            if (!(result.rows || []).length) {
              historyHost.replaceChildren(empty(
                '暂无人数历史。桌面端刷新群信息后生成。'));
              return;
            }
            historyHost.replaceChildren(
              h('div', { class: 'row-title', style: 'margin-bottom:8px' },
                row.name + ' · 人数历史（最新在前）'),
              groupTable('history', result.rows, [
                { key: 'time', label: '采集时间', width: 180 },
                { key: 'members', label: '人数', numeric: true, width: 90,
                  render: function (item) { return item.members == null ? '-' : fmtNumber(item.members); } },
                { key: 'name', label: '群名', width: 160 }
              ], 'fg-history-table'));
          }).catch(function (error) {
            if (!currentFanGroups() || state.fangroups.open !== row.no) return;
            setError(historyHost, error, function () { loadHistory(row); });
          });
      }

      var qqInput = h('input', {
        class: 'input grow', type: 'password', autocomplete: 'new-password',
        placeholder: '完整群资料分享链接（免登录）或群号（需登录）', 'aria-label': '单个QQ群资料分享链接或群号'
      });
      var queryBtn = h('button', { class: 'btn primary', type: 'button' },
        '查询 / 订阅');
      var exportBtn = h('button', { class: 'btn', type: 'button' },
        '导出 Excel');
      var avatarsBtn = h('button', { class: 'btn', type: 'button' },
        '下载头像');
      var qqJobHost = h('div');
      actions.register(qqInput); actions.register(queryBtn); actions.register(avatarsBtn); actions.register(exportBtn);

      queryBtn.addEventListener('click', function () {
        if (!qqInput.value.trim()) { toast('请粘贴完整群资料分享链接或群号', 'warning'); return; }
        actions.preview('custom', qqInput.value);
      });
      exportBtn.addEventListener('click', function () { actions.download('/api/tools/fangroups/qq/export', {}, 'QQ群人数.xlsx'); });
      avatarsBtn.addEventListener('click', function () { actions.run('avatars', '/api/tools/fangroups/qq/avatars', {}); });

      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '平台'),
          h('select', { class: 'select' },
            h('option', { value: 'qqgroup' }, 'QQ群')),
          qqInput, queryBtn),
        h('div', { class: 'toolbar', style: 'margin-top:8px' },
          exportBtn, avatarsBtn,
          h('span', { style: 'flex:1' }), refreshListBtn),
        h('div', { class: 'muted small', style: 'margin-top:6px' },
          '完整群资料分享链接免登录，群号查询需登录。导出为桌面同格式 Excel，'
          + '头像按群目录保存、已有文件复用。'),
        qqJobHost));
      root.appendChild(h('div', { class: 'card fg-qq-actions' },
        h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, 'QQ群订阅与人数'),
          h('span', { class: 'grow' }), qqRefreshBtn, refreshListBtn,
          exportBtn, avatarsBtn),
        h('div', { class: 'muted small' },
          '刷新人数会为全部已订阅群保存新记录；取消订阅会保留既有人数历史和头像。'),
        qqRefreshJobHost, qqRefreshErrorsHost));
      root.appendChild(profileHost);
      root.appendChild(tableHost);
      root.appendChild(historyHost);
      draw();
      if (state.fangroups.publicResult) displayPublic({ status: 'done', result: state.fangroups.publicResult });
      actions.activate();
      var timer = setInterval(function () { if (!currentFanGroups()) clearInterval(timer); else actions.sync(); }, 1000);
    }).catch(function (error) {
      if (!currentFanGroups()) return;
      setError(root, error, function () { renderFanGroups(root); });
    });
  }

  function renderDouyinIndex(root) {
    var view = {};
    state.douyin.view = view;
    setLoading(root, '正在读取抖音指数快照…');
    api('/api/douyin-index').then(function (data) {
      if (state.route !== 'douyin_index' || state.douyin.view !== view) return;
      root.replaceChildren();
      var reports = data.reports || [];
      var keyword = h('input', {
        class: 'input grow', placeholder: '达人名称或抖音号'
      });
      var daysSel = h('select', { class: 'select' },
        h('option', { value: '30' }, '近 30 天'),
        h('option', { value: '90' }, '近 90 天'),
        h('option', { value: '180' }, '近 180 天'),
        h('option', { value: '365' }, '近 1 年'));
      var searchBtn = h('button', { class: 'btn', type: 'button' }, '搜索达人');
      var searchHost = h('div', { style: 'margin-top:8px' });
      var fetchJobHost = h('div');
      var fetchResultHost = h('div', { class: 'muted small', style: 'margin-top:8px' });
      if (state.douyin.lastResult) {
        fetchResultHost.textContent = state.douyin.lastResult.summary || '';
        var lastErrors = state.douyin.lastResult.writeback
          && state.douyin.lastResult.writeback.errors || [];
        lastErrors.forEach(function (message) {
          fetchResultHost.appendChild(h('div', { class: 'error' }, message));
        });
      }
      var searching = false;
      var fetching = !!state.douyin.fetchTask;
      function isCurrentView() {
        return state.route === 'douyin_index' && state.douyin.view === view;
      }
      function setFetching(busy) {
        fetching = busy;
        keyword.disabled = busy || searching;
        daysSel.disabled = busy || searching;
        searchBtn.disabled = busy || searching;
        searchHost.querySelectorAll('button').forEach(function (button) {
          button.disabled = busy;
          if (button.hasAttribute('data-fetch-author')) {
            button.textContent = busy ? '抓取中…' : '确认并抓取';
          }
        });
      }
      function watchFetch(task) {
        if (!task.job) {
          fetchJobHost.textContent = '正在提交抓取任务…';
          return;
        }
        watchJob(fetchJobHost, task.job, null, {
          cancelable: true,
          indeterminate: true,
          onSettled: function (done) {
            if (state.douyin.fetchTask !== task) return;
            state.douyin.fetchTask = null;
            if (done.status === 'error') {
              state.douyin.lastResult = { summary: '抓取失败：'
                + (done.error || '请检查登录状态、网络与目录权限后重试') };
            } else if (done.status === 'cancelled') {
              state.douyin.lastResult = done.result || {
                summary: '已取消，已保存的快照与已完成的回写保留；可在资产库刷新查看。'
              };
            } else {
              state.douyin.lastResult = done.result || {};
              if (done.result && done.result.name) {
                state.douyin.name = done.result.name;
                state.douyin.history = null;
              }
            }
            setFetching(false);
            fetchJobHost.replaceChildren();
            if (state.route === 'douyin_index') {
              if (done.status === 'error' && state.douyin.view === view) {
                fetchResultHost.textContent = state.douyin.lastResult.summary;
              } else renderDouyinIndex(root);
            }
          }
        });
      }
      searchBtn.addEventListener('click', function () {
        if (!isCurrentView() || searching || state.douyin.fetchTask) return;
        if (!keyword.value.trim()) {
          toast('请输入达人名称或抖音号', 'warning');
          return;
        }
        var query = keyword.value.trim();
        searching = true;
        setFetching(false);
        searchBtn.textContent = '搜索中…';
        searchHost.replaceChildren(h('div', { class: 'muted small' },
          '正在搜索…'));
        post('/api/douyin-index/search', { keyword: query })
          .then(function (result) {
            if (!isCurrentView()) return;
            searching = false;
            setFetching(!!state.douyin.fetchTask);
            searchBtn.textContent = '搜索达人';
            if (keyword.value.trim() !== query || state.douyin.fetchTask) return;
            var items = result.items || [];
            if (!items.length) {
              searchHost.replaceChildren(empty('没有匹配的达人。'));
              return;
            }
            var head = h('tr', null, h('th', null, '达人'),
              h('th', null, '抖音号'), h('th', { class: 'num' }, '粉丝'),
              h('th', null, '操作'));
            var body = h('tbody');
            items.forEach(function (item) {
              var btn = h('button', {
                class: 'btn mini primary', type: 'button',
                'data-fetch-author': item.uid
              }, '确认并抓取');
              btn.addEventListener('click', function () {
                if (!isCurrentView() || searching || fetching || state.douyin.fetchTask
                  || keyword.value.trim() !== query || !searchHost.contains(btn)) return;
                var task = { job: null };
                state.douyin.fetchTask = task;
                state.douyin.lastResult = null;
                setFetching(true);
                fetchResultHost.textContent = '';
                watchFetch(task);
                post('/api/douyin-index/fetch', {
                  uid: item.uid, days: Number(daysSel.value) || 30, confirmed: true
                }).then(function (job) {
                  task.job = job.job;
                  if (state.route === 'douyin_index') {
                    if (state.douyin.view === view) watchFetch(task);
                    else renderDouyinIndex(root);
                  }
                }).catch(function (error) {
                  if (state.douyin.fetchTask !== task) return;
                  state.douyin.fetchTask = null;
                  state.douyin.lastResult = { summary: '抓取失败：' + error.message };
                  setFetching(false);
                  fetchJobHost.replaceChildren();
                  if (state.route === 'douyin_index') {
                    if (state.douyin.view === view) {
                      fetchResultHost.textContent = state.douyin.lastResult.summary;
                    } else renderDouyinIndex(root);
                  }
                });
              });
              body.appendChild(h('tr', null,
                h('td', { class: 'ellipsis' }, item.name || item.uid),
                h('td', { class: 'muted small' }, item.douyin_id || '-'),
                h('td', { class: 'num' }, fmtNumber(item.fans)),
                h('td', null, btn)));
            });
            var cancelSelection = h('button', { class: 'btn', type: 'button' }, '取消');
            cancelSelection.addEventListener('click', function () {
              if (fetching || state.douyin.fetchTask) return;
              searchHost.replaceChildren();
            });
            searchHost.replaceChildren(
              h('div', { class: 'small', style: 'margin-bottom:8px' },
                '确认所选达人后立即抓取并回写已有资产：将保存指数快照，并按视频 ID 更新点赞、评论、分享、收藏与指数来源信息。'
                + '不改标题、文件和人工信息；未匹配的作品不新建，旧快照不覆盖较新数据。'),
              h('div', { class: 'table-wrap' },
              h('table', { class: 'db-table' },
                h('thead', null, head), body)),
              h('div', { class: 'toolbar', style: 'margin-top:8px' }, cancelSelection));
          }).catch(function (error) {
            if (!isCurrentView()) return;
            searching = false;
            setFetching(!!state.douyin.fetchTask);
            searchBtn.textContent = '搜索达人';
            searchHost.replaceChildren(h('div', {
              class: 'muted small', style: 'color:var(--danger)'
            }, '搜索失败：' + error.message));
          });
      });
      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title' }, '搜索达人并回写资产'),
        h('div', { class: 'toolbar', style: 'margin-top:8px' },
          keyword, daysSel, searchBtn,
          h('span', { class: 'muted small' },
            '确认达人后自动抓取，保存指数快照并回写已有抖音资产。')),
        searchHost, fetchJobHost, fetchResultHost));
      setFetching(!!state.douyin.fetchTask);
      if (state.douyin.fetchTask) watchFetch(state.douyin.fetchTask);
      if (!reports.length) {
        root.appendChild(empty(
          '暂无本地快照。可搜索达人后抓取，或到桌面端「抖音指数」抓取。'));
        return;
      }
      var names = reports.map(function (item) { return item.name; });
      if (names.indexOf(state.douyin.name) < 0) {
        state.douyin.name = names[0];
      }
      var select = h('select', { class: 'select', 'aria-label': '抖音指数达人', style: 'max-width:100%;min-width:0' });
      reports.forEach(function (item) {
        select.appendChild(h('option', {
          value: item.name,
          selected: item.name === state.douyin.name
        }, item.nick + (item.fetched_at ? '（' + item.fetched_at + '）' : '')));
      });
      select.value = state.douyin.name;
      select.addEventListener('change', function () {
        state.douyin.name = select.value;
        loadSelectedReport();
      });
      var refreshBtn = h('button', {
        class: 'btn', type: 'button'
      }, '刷新');
      refreshBtn.addEventListener('click', function () {
        renderDouyinIndex(root);
      });
      var summary = h('div', {
        class: 'muted small', style: 'margin:8px 0'
      });
      var tabs = h('div', { class: 'tabs' });
      var tabHost = h('div');
      var TABS = [['core', '核心指标'], ['trend', '每日趋势'],
        ['videos', '达人视频'], ['fans', '粉丝分析'],
        ['similar', '相似达人'], ['history', '历史']];
      TABS.forEach(function (item) {
        tabs.appendChild(h('button', {
          class: 'tab' + (state.douyin.tab === item[0] ? ' active' : ''),
          type: 'button',
          onclick: function () {
            state.douyin.tab = item[0];
            tabs.querySelectorAll('.tab').forEach(function (button, index) {
              button.classList.toggle('active', TABS[index][0] === item[0]);
            });
            renderTab();
          }
        }, item[1]));
      });
      root.appendChild(h('div', { class: 'card' },
        h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '达人'), select,
          h('span', { class: 'muted small', style: 'margin-left:8px' },
            '切换达人只查看本地快照'),
          h('span', { style: 'flex:1' }), refreshBtn)));
      root.appendChild(summary);
      root.appendChild(tabs);
      root.appendChild(tabHost);

      var report = null;
      var reportGeneration = 0;

      function deltaClass(raw) {
        if (typeof raw !== 'number') return '';
        if (raw > 0) return ' delta-up';
        if (raw < 0) return ' delta-down';
        return '';
      }

      function tableOf(head, body) {
        return h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, head), body));
      }

      function loadReport() {
        var target = state.douyin.name;
        var generation = ++reportGeneration;
        function current() {
          return isCurrentView() && generation === reportGeneration
            && state.douyin.name === target && state.douyin.tab !== 'history';
        }
        setLoading(tabHost, '正在读取达人报表…');
        api('/api/douyin-index/report?name=' + encodeURIComponent(target))
          .then(function (result) {
            if (!current()) return;
            report = result;
            var author = result.author || {};
            var meta = result.meta || {};
            summary.textContent = author.name + '（抖音号 '
              + (author.uid || '-') + '）'
              + (author.tags ? ' · ' + author.tags : '')
              + ' · 粉丝 ' + author.fans + ' · 总获赞 ' + author.likes
              + ' · 作品 ' + (author.items == null ? '-' : author.items)
              + (meta.fetched_at ? ' · 采集于 ' + meta.fetched_at : '')
              + (meta.days ? ' · 统计 ' + meta.days + ' 天' : '');
            renderTab();
          }).catch(function (error) {
            if (current()) setError(tabHost, error, loadReport);
          });
      }

      function loadSelectedReport() {
        var selected = reports.find(function (item) { return item.name === state.douyin.name; });
        report = null;
        summary.textContent = '';
        var historyOnly = !!(selected && selected.history_only);
        if (historyOnly) {
          state.douyin.tab = 'history';
          summary.textContent = '未找到可读取的最新报表，仍可查看本地历史。';
        }
        if (!state.douyin.history || state.douyin.history.target !== state.douyin.name) {
          state.douyin.history = { target: state.douyin.name, selected: '', page: 1,
            order: '', asc: true, weights: [] };
        }
        tabs.querySelectorAll('.tab').forEach(function (button, index) {
          button.disabled = historyOnly && TABS[index][0] !== 'history';
          button.classList.toggle('active', TABS[index][0] === state.douyin.tab);
        });
        renderTab();
      }

      function renderTab() {
        reportGeneration += 1;
        tabHost.replaceChildren();
        var history = state.douyin.tab === 'history';
        summary.hidden = history && !!report;
        if (history) { renderHistory(); return; }
        if (!report) { loadReport(); return; }
        if (state.douyin.tab === 'core') renderCore();
        else if (state.douyin.tab === 'trend') renderTrend();
        else if (state.douyin.tab === 'videos') renderVideos();
        else if (state.douyin.tab === 'fans') renderFans();
        else renderSimilar();
      }

      function renderCore() {
        var head = h('tr', null, h('th', null, '指标'));
        ['昨日', '近7天', '近15天', '近30天'].forEach(function (title) {
          head.appendChild(h('th', { class: 'num' }, title));
          head.appendChild(h('th', { class: 'num' }, title + '环比'));
        });
        var body = h('tbody');
        (report.core || []).forEach(function (row) {
          var tr = h('tr', null, h('td', null, row.label));
          row.cells.forEach(function (cell) {
            tr.appendChild(h('td', { class: 'num' }, cell.value));
            tr.appendChild(h('td', {
              class: 'num' + deltaClass(cell.exchange_raw)
            }, cell.exchange));
          });
          body.appendChild(tr);
        });
        var avgHead = h('tr', null,
          h('th', null, '稿均指标'), h('th', { class: 'num' }, '近7天'),
          h('th', { class: 'num' }, '环比'), h('th', { class: 'num' }, '近30天'),
          h('th', { class: 'num' }, '环比'));
        var avgBody = h('tbody');
        (report.avg || []).forEach(function (row) {
          avgBody.appendChild(h('tr', null,
            h('td', null, row.label),
            h('td', { class: 'num' }, row.week),
            h('td', {
              class: 'num' + deltaClass(row.week_exchange_raw)
            }, row.week_exchange),
            h('td', { class: 'num' }, row.month),
            h('td', {
              class: 'num' + deltaClass(row.month_exchange_raw)
            }, row.month_exchange)));
        });
        tabHost.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '核心指标（昨日 / 近7天 / 近15天 / 近30天）'));
        tabHost.appendChild(tableOf(head, body));
        tabHost.appendChild(h('div', {
          class: 'row-title', style: 'margin:14px 0 8px'
        }, '稿均指标'));
        tabHost.appendChild(tableOf(avgHead, avgBody));
      }

      function renderTrend() {
        if (!(report.trend || []).length) {
          tabHost.appendChild(empty('暂无趋势数据。'));
          return;
        }
        var head = h('tr', null, h('th', null, '日期'),
          h('th', { class: 'num' }, '新增点赞'),
          h('th', { class: 'num' }, '净增粉丝'),
          h('th', { class: 'num' }, '新增分享'),
          h('th', { class: 'num' }, '新增评论'),
          h('th', { class: 'num' }, '新增作品'));
        var body = h('tbody');
        report.trend.forEach(function (row) {
          body.appendChild(h('tr', null,
            h('td', null, row.date),
            h('td', { class: 'num' }, row.like),
            h('td', { class: 'num' }, row.fans),
            h('td', { class: 'num' }, row.share),
            h('td', { class: 'num' }, row.comment),
            h('td', { class: 'num' }, row.item)));
        });
        tabHost.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '每日趋势 · 共 ' + report.trend.length + ' 天'));
        tabHost.appendChild(tableOf(head, body));
      }

      function renderVideos() {
        if (!(report.videos || []).length) {
          tabHost.appendChild(empty('暂无作品数据。'));
          return;
        }
        var head = h('tr', null, h('th', null, '发布日期'), h('th', null, '内容'),
          h('th', { class: 'num' }, '点赞量'), h('th', { class: 'num' }, '评论量'),
          h('th', { class: 'num' }, '分享量'), h('th', { class: 'num' }, '收藏量'),
          h('th', { class: 'num' }, '视频指数'));
        var body = h('tbody');
        report.videos.forEach(function (row) {
          body.appendChild(h('tr', null,
            h('td', null, row.date),
            h('td', { class: 'ellipsis' }, row.url
              ? h('a', { href: row.url, target: '_blank',
                rel: 'noopener noreferrer' }, row.text || '-')
              : (row.text || '-')),
            h('td', { class: 'num' }, row.like),
            h('td', { class: 'num' }, row.comment),
            h('td', { class: 'num' }, row.share),
            h('td', { class: 'num' }, row.favorite),
            h('td', { class: 'num' }, row.index)));
        });
        tabHost.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '达人视频 · 共 ' + report.videos.length + ' 条'));
        tabHost.appendChild(tableOf(head, body));
      }

      function renderFans() {
        if (!(report.fans || []).length) {
          tabHost.appendChild(empty('暂无粉丝画像。'));
          return;
        }
        var head = h('tr', null, h('th', null, '维度'), h('th', null, '项目'),
          h('th', { class: 'num' }, '占比'), h('th', { class: 'num' }, 'TGI'));
        var body = h('tbody');
        report.fans.forEach(function (row) {
          body.appendChild(h('tr', null,
            h('td', null, row.dimension),
            h('td', null, row.name),
            h('td', { class: 'num' }, row.pct),
            h('td', { class: 'num' }, row.tgi)));
        });
        tabHost.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '粉丝画像 · 共 ' + report.fans.length + ' 项（TGI>100 表示偏好度高于大盘）'));
        tabHost.appendChild(tableOf(head, body));
      }

      function renderHistory() {
        var saved = state.douyin.history;
        var generation = ++reportGeneration;
        function current() {
          return isCurrentView() && generation === reportGeneration
            && state.douyin.tab === 'history' && state.douyin.name === saved.target;
        }
        setLoading(tabHost, '正在读取抖音指数历史…');
        api('/api/douyin-index/history?name=' + encodeURIComponent(saved.target))
          .then(function (result) {
            if (!current()) return;
            var rows = (result.records || []).map(function (record) {
              var stamp = record.fetched_at + (record.occurrence ? ' · #' + record.occurrence : '');
              return Object.assign({ fetched_at: record.fetched_at, stamp: stamp, source: record,
                id: JSON.stringify([stamp, record.values]) }, record.values);
            });
            var scope = result.truncated ? '已载入 ' + rows.length + ' 次记录，部分记录超出读取范围'
              : '共 ' + rows.length + ' 次记录';
            if (result.skipped) scope += ' · 已跳过 ' + result.skipped + ' 份无法读取的快照';
            if (rows.length) scope += ' · ↑↓ 表示与前次采集相比的变化，同秒记录不比较';
            tabHost.replaceChildren(h('div', { class: 'muted small', style: 'margin:8px 0' }, scope));
            if (!rows.length) {
              tabHost.appendChild(empty('该达人没有可读取的历史快照，请检查文件或完成抓取后刷新。'));
              return;
            }
            var columns = [
              { key: 'fetched_at', label: '采集时间' }, { key: 'fans', label: '粉丝' },
              { key: 'likes', label: '总获赞' }, { key: 'items', label: '作品' },
              { key: 'week_likes', label: '7日新增点赞' }, { key: 'week_fans', label: '7日净增粉丝' },
              { key: 'week_shares', label: '7日新增分享' }, { key: 'week_comments', label: '7日新增评论' },
              { key: 'week_items', label: '7日新增作品' }
            ];
            var selection = h('div', { class: 'card', style: 'margin-bottom:10px', 'aria-live': 'polite' });
            var tableHost = h('div');
            tabHost.appendChild(selection);
            tabHost.appendChild(tableHost);
            function number(value) { return typeof value === 'number' ? fmtNumber(value) : '-'; }
            function choose(row, tr) {
              var previous = tableHost.querySelector('tr.selected');
              if (previous) {
                previous.classList.remove('selected');
                previous.setAttribute('aria-selected', 'false');
              }
              saved.selected = row.id;
              tr.classList.add('selected');
              tr.setAttribute('aria-selected', 'true');
              var values = h('div', { style: 'display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,clamp(135px,20%,240px)),1fr));gap:8px;margin-top:8px' });
              columns.slice(1).forEach(function (column) {
                values.appendChild(h('div', { style: 'overflow-wrap:anywhere' },
                  h('span', { class: 'muted small' }, column.label + ' '), number(row[column.key])));
              });
              selection.replaceChildren(h('div', { class: 'row-title', style: 'overflow-wrap:anywhere' },
                saved.target + ' · ' + row.stamp), values);
            }
            function draw(locate) {
              var ordered = sortRows(rows, columns, saved);
              var index = ordered.findIndex(function (row) { return row.id === saved.selected; });
              if (locate) saved.page = index < 0 ? 1 : Math.floor(index / 200) + 1;
              var start = (saved.page - 1) * 200;
              var head = h('tr'), body = h('tbody');
              columns.forEach(function (column, col) {
                var active = saved.order === column.key;
                var th = h('th', { class: 'sortable' + (col ? ' num' : ''), tabindex: '0',
                  'aria-sort': !active ? 'none' : saved.asc ? 'ascending' : 'descending',
                  style: 'white-space:normal;overflow-wrap:anywhere', title: '升序、降序、恢复采集顺序' },
                  column.label + (active ? (saved.asc ? ' ↑' : ' ↓') : ''));
                function sort() {
                  cycleSort(saved, column.key);
                  saved.page = 1;
                  draw(false);
                  tableHost.querySelectorAll('th')[col].focus({ preventScroll: true });
                }
                th.addEventListener('click', sort);
                th.addEventListener('keydown', function (event) {
                  if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); sort(); }
                });
                head.appendChild(th);
              });
              var shown = ordered.slice(start, start + 200);
              shown.forEach(function (row) {
                var tr = h('tr', { tabindex: '0', 'aria-selected': 'false', style: 'cursor:pointer' });
                tr.addEventListener('click', function () { choose(row, tr); });
                tr.addEventListener('keydown', function (event) {
                  if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); choose(row, tr); }
                });
                columns.forEach(function (column, col) {
                  var change = row.source.changes[column.key];
                  var text = col ? number(row[column.key]) : row.stamp;
                  if (change) text += (change > 0 ? ' ↑' : ' ↓') + fmtNumber(Math.abs(change));
                  var tip = text + (typeof change === 'number' ? '\n前次采集：' + row.source.previous_at : '');
                  tr.appendChild(h('td', { class: col ? 'num' + deltaClass(change) : '',
                    'data-label': column.label, title: tip }, text));
                });
                body.appendChild(tr);
              });
              var table = h('table', { class: 'db-table task-overview-table task-readable-table',
                'aria-label': '本地抖音指数历史记录', style: 'min-width:0;table-layout:fixed;width:100%' },
                h('thead', null, head), body);
              var paging = h('div', { class: 'pager', style: 'margin:0;flex-wrap:wrap' });
              pager(paging, saved.page, Math.ceil(rows.length / 200), rows.length,
                function (page) { saved.page = page; draw(false); });
              var footer = h('div', { class: 'toolbar', style: 'margin-top:8px;justify-content:flex-end' }, paging);
              var viewport = h('div', { class: 'table-wrap', style: 'max-height:clamp(300px,50vh,680px)' }, table);
              tableHost.replaceChildren(viewport, footer);
              table.tHead.style.cssText = 'position:sticky;top:0;z-index:1;background:var(--panel)';
              columnTools(table, footer, columns, shown, saved.weights, { menuHost: tableHost });
              var target = index >= start && index < start + shown.length ? index - start : 0;
              choose(shown[target], body.children[target]);
              if (target > 0) {
                viewport.scrollTop = body.children[target].getBoundingClientRect().top
                  - viewport.getBoundingClientRect().top - table.tHead.offsetHeight - 1;
              }
            }
            draw(true);
          }).catch(function (error) {
            if (current()) setError(tabHost, error, renderHistory);
          });
      }

      function renderSimilar() {
        if (!(report.similar || []).length) {
          tabHost.appendChild(empty('暂无相似达人。'));
          return;
        }
        var head = h('tr', null, h('th', { class: 'num' }, '排名'),
          h('th', null, '达人'), h('th', null, '抖音号'),
          h('th', { class: 'num' }, '粉丝'), h('th', { class: 'num' }, '总获赞'),
          h('th', { class: 'num' }, '作品'), h('th', null, '标签'));
        var body = h('tbody');
        report.similar.forEach(function (row) {
          body.appendChild(h('tr', null,
            h('td', { class: 'num' }, row.rank == null ? '-' : row.rank),
            h('td', null, row.name || '-'),
            h('td', null, row.uid || '-'),
            h('td', { class: 'num' }, row.fans),
            h('td', { class: 'num' }, row.likes),
            h('td', { class: 'num' }, row.items == null ? '-' : row.items),
            h('td', null, row.tags || '-')));
        });
        tabHost.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '相似达人 · 共 ' + report.similar.length + ' 位'));
        tabHost.appendChild(tableOf(head, body));
      }

      loadSelectedReport();
    }).catch(function (error) {
      if (state.route !== 'douyin_index' || state.douyin.view !== view) return;
      setError(root, error, function () { renderDouyinIndex(root); });
    });
  }

  function renderWeiboChaohua(root) {
    if (root._chaohuaCleanup) root._chaohuaCleanup();
    var generation = (root._chaohuaGeneration || 0) + 1;
    root._chaohuaGeneration = generation;
    function currentChaohua() { return root.isConnected && root._chaohuaGeneration === generation && state.route === 'weibo_chaohua'; }
    setLoading(root, '正在读取超话本地数据…');
    api('/api/weibo-chaohua').then(function (data) {
      if (!currentChaohua()) return;
      root.replaceChildren();
      var topics = data.topics || [];

      var topicInput = h('input', {
        class: 'input grow',
        placeholder: '超话链接或 100808 开头的超话 ID'
      });
      var parseBtn = h('button', { class: 'btn primary', type: 'button' },
        '解析超话');
      var collectBtn = h('button', {
        class: 'btn primary', type: 'button', disabled: true
      }, '开始采集');
      var exportBtn = h('button', {
        class: 'btn', type: 'button', disabled: true
      }, '导出 Excel');
      var parsedHost = h('div');
      var jobHost = h('div');
      var activeTopic = '';
      var channels = [];
      var busy = false, exportReady = false, historyRequest = 0;
      var resultView = null;
      function syncChaohua() {
        if (!currentChaohua()) return;
        parseBtn.disabled = busy; topicInput.disabled = busy;
        collectBtn.disabled = busy || !channels.length;
        exportBtn.disabled = busy || !exportReady;
        parsedHost.querySelectorAll('input').forEach(function (node) { node.disabled = busy; });
      }

      function renderChannels() {
        if (!channels.length) {
          parsedHost.replaceChildren(empty('解析后在这里选择要采集的频道。'));
          return;
        }
        var body = h('tbody');
        channels.forEach(function (channel, index) {
          var box = h('input', { type: 'checkbox', checked: true });
          var pages = h('input', {
            class: 'input', type: 'number', value: String(channel.max_pages || 10),
            min: '1', max: '500', style: 'width:68px'
          });
          channels[index].checked = true;
          box.addEventListener('change', function () {
            channels[index].checked = box.checked;
          });
          pages.addEventListener('input', function () {
            channels[index].max_pages = Number(pages.value) || 10;
          });
          body.appendChild(h('tr', null,
            h('td', null, box),
            h('td', { class: 'ellipsis' }, channel.name || '频道'),
            h('td', { class: 'ellipsis', title: channel.flow_id,
              style: 'max-width:110px' }, channel.flow_id || '-'),
            h('td', null, pages)));
        });
        parsedHost.replaceChildren(
          h('div', { class: 'muted small', style: 'margin:8px 0' },
            '已解析「' + (data2.nick || activeTopic) + '」 · ' + channels.length
            + ' 个频道 · 每页约 15 条，1 秒 / 页'),
          h('div', { class: 'table-wrap' },
            h('table', { class: 'db-table' },
              h('thead', null, h('tr', null,
                h('th', { style: 'width:36px' }, '采集'),
                h('th', null, '频道'), h('th', null, 'flowId'),
                h('th', null, '最大页数'))), body)));
        collectBtn.disabled = false;
      }

      var data2 = {};

      parseBtn.addEventListener('click', function () {
        if (busy || !currentChaohua()) return;
        if (!topicInput.value.trim()) {
          toast('请输入超话链接或 ID', 'warning');
          return;
        }
        busy = true;
        parseBtn.disabled = true;
        parseBtn.textContent = '解析中…';
        exportReady = false; syncChaohua();
        post('/api/tools/weibo-chaohua/parse', { text: topicInput.value })
          .then(function (result) {
            if (!currentChaohua()) return;
            watchJob(jobHost, result.job, function (job) {
              if (!currentChaohua()) return;
              var outcome = job.result || {};
              data2 = outcome;
              activeTopic = outcome.topic_id || '';
              channels = (outcome.channels || []).map(function (channel) {
                return {
                  name: channel.name, flow_id: channel.flow_id,
                  max_pages: channel.max_pages || 10, checked: true
                };
              });
              renderChannels();
              toast(outcome.summary || '解析完成', 'success');
            }, {
              cancelable: true,
              onSettled: function (job) {
                if (!currentChaohua()) return;
                busy = false; syncChaohua();
                parseBtn.disabled = false;
                parseBtn.textContent = '解析超话';
                if (job.status === 'error') {
                  toast('解析失败：' + (job.error || '未知错误'), 'error');
                }
              }
            });
          }).catch(function (error) {
            if (!currentChaohua()) return;
            busy = false; syncChaohua();
            parseBtn.disabled = false;
            parseBtn.textContent = '解析超话';
            toast('解析失败：' + error.message, 'error');
          });
      });

      collectBtn.addEventListener('click', function () {
        if (busy || !currentChaohua()) return;
        var selected = channels.filter(function (channel) {
          return channel.checked;
        }).map(function (channel) {
          return { name: channel.name, flow_id: channel.flow_id,
            max_pages: channel.max_pages };
        });
        if (!selected.length) {
          toast('请至少勾选一个频道', 'warning');
          return;
        }
        busy = true;
        collectBtn.disabled = true;
        collectBtn.textContent = '采集中…';
        exportReady = false; syncChaohua();
        if (resultView) resultView.clear('正在采集；本次结果将在任务结束后显示。');
        post('/api/tools/weibo-chaohua/collect', {
          topic_id: activeTopic, channels: selected
        }).then(function (result) {
          if (!currentChaohua()) return;
          watchJob(jobHost, result.job, function (job) {
            if (!currentChaohua()) return;
            var outcome = job.result || {};
            toast(outcome.summary || '采集完成',
              outcome.db_error ? 'warning' : 'success');
            if (outcome.db_error) {
              jobHost.appendChild(h('div', { class: 'muted small' },
                '入库失败：' + outcome.db_error));
            }
            exportReady = outcome.total > 0;
          }, {
            cancelable: true,
            onSettled: function (job) {
              if (!currentChaohua()) return;
              var outcome = job.result || {};
              busy = false; exportReady = outcome.total > 0; syncChaohua();
              if (resultView) {
                if (outcome.result_id) resultView.show(outcome.result_id);
                else resultView.clear(outcome.result_error || '本次采集未生成可查看的结果；历史累计不能替代本次结果。');
              }
              if (outcome.result_error) jobHost.appendChild(h('div', { class: 'small', role: 'status' }, '本次结果不可用：' + outcome.result_error));
              collectBtn.disabled = false;
              collectBtn.textContent = '开始采集';
              if (job.status === 'error') {
                toast('采集失败：' + (job.error || '未知错误'), 'error');
              }
            }
          });
        }).catch(function (error) {
          if (!currentChaohua()) return;
          busy = false; syncChaohua();
          if (resultView) resultView.clear('采集请求未确认：' + error.message + '。请先核对任务状态。');
          collectBtn.disabled = false;
          collectBtn.textContent = '开始采集';
          toast('采集失败：' + error.message, 'error');
        });
      });

      exportBtn.addEventListener('click', function () {
        if (!activeTopic || busy || !exportReady || !currentChaohua()) return;
        busy = true; syncChaohua();
        downloadPost('/api/tools/weibo-chaohua/export',
          { topic_id: activeTopic }, '超话数据.xlsx').then(function () {
          toast('超话数据已导出', 'success');
        }).catch(function (error) {
          toast('导出失败：' + error.message, 'error');
        }).then(function () { if (currentChaohua()) { busy = false; syncChaohua(); } });
      });

      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '解析与采集'),
        h('div', { class: 'toolbar' },
          topicInput, parseBtn),
        h('div', { class: 'toolbar', style: 'margin-top:8px' },
          collectBtn, exportBtn,
          h('span', { style: 'flex:1' })),
        parsedHost, jobHost));

      var currentResultsHost = h('div'); root.appendChild(currentResultsHost);
      if (typeof window.createChaohuaResultsView === 'function') {
        resultView = window.createChaohuaResultsView({ host: currentResultsHost, h: h, post: post,
          pager: pager, statCard: statCard, fmtNumber: fmtNumber, columnTools: columnTools,
          cycleSort: cycleSort, sortRows: sortRows, isCurrent: currentChaohua });
        var observer = new MutationObserver(function () { if (!currentChaohua()) cleanup(); });
        function cleanup() { observer.disconnect(); resultView.destroy(); if (root._chaohuaCleanup === cleanup) root._chaohuaCleanup = null; }
        root._chaohuaCleanup = cleanup; observer.observe(document.body, { childList: true, subtree: true });
      } else currentResultsHost.appendChild(h('div', { class: 'card small', role: 'status' }, '本次结果组件未加载，请刷新页面重试。'));
      syncChaohua();

      if (!topics.length) {
        root.appendChild(empty(data.note || '本地暂无超话数据。'));
        return;
      }
      if (!topics.some(function (item) {
        return item.topic_id === state.chaohua.topic;
      })) {
        state.chaohua.topic = topics[0].topic_id;
      }
      var select = h('select', { class: 'select' });
      topics.forEach(function (item) {
        select.appendChild(h('option', {
          value: item.topic_id,
          selected: item.topic_id === state.chaohua.topic
        }, item.nick + '（' + item.topic_id + '）'));
      });
      select.value = state.chaohua.topic;
      select.addEventListener('change', function () {
        state.chaohua.topic = select.value;
        load();
      });
      var refreshBtn = h('button', {
        class: 'btn', type: 'button'
      }, '刷新');
      refreshBtn.addEventListener('click', function () {
        renderWeiboChaohua(root);
      });
      var summary = h('div', {
        class: 'muted small', style: 'margin:8px 0'
      });
      var contentHost = h('div');
      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'toolbar' },
          h('span', { class: 'row-title' }, '历史累计'),
          h('span', { class: 'muted small' }, '超话'), select,
          h('span', { class: 'muted small', style: 'margin-left:8px' },
            '查看本地累计'),
          h('span', { style: 'flex:1' }), refreshBtn),
        h('div', { class: 'muted small', style: 'margin-top:6px' },
          '本地累计数据来自超话数据库；采集结果入库后可导出与桌面同格式的 Excel。')));
      root.appendChild(summary);
      root.appendChild(contentHost);

      function section(title, labels, rows, emptyText, buildCells, numeric) {
        var card = h('div', { class: 'card', style: 'margin-bottom:12px' });
        card.appendChild(h('div', {
          class: 'row-title', style: 'margin-bottom:8px'
        }, title));
        if (!rows.length) {
          card.appendChild(empty(emptyText));
          return card;
        }
        var head = h('tr');
        labels.forEach(function (label, index) {
          head.appendChild(h('th', {
            class: numeric.indexOf(index) >= 0 ? 'num' : ''
          }, label));
        });
        var body = h('tbody');
        rows.forEach(function (row) {
          var tr = h('tr');
          buildCells(row).forEach(function (cell, index) {
            if (cell && cell.nodeType) {
              tr.appendChild(h('td', {
                class: numeric.indexOf(index) >= 0 ? 'num' : ''
              }, cell));
            } else {
              tr.appendChild(h('td', {
                class: (numeric.indexOf(index) >= 0 ? 'num ' : '')
                  + (index === 2 ? 'ellipsis' : '')
              }, cell));
            }
          });
          body.appendChild(tr);
        });
        card.appendChild(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' },
            h('thead', null, head), body)));
        return card;
      }

      function num(value) {
        return value == null ? '-' : fmtNumber(value);
      }

      function load() {
        if (!currentChaohua()) return;
        var sequence = ++historyRequest, topicId = state.chaohua.topic;
        setLoading(contentHost, '正在读取历史分析…');
        api('/api/weibo-chaohua/analysis?topic_id='
          + encodeURIComponent(topicId))
          .then(function (result) {
            if (!currentChaohua() || sequence !== historyRequest || topicId !== state.chaohua.topic) return;
            var topic = result.topic || {};
            var lastRun = result.last_run || {};
            summary.textContent = topic.nick + '（' + topic.topic_id + '）'
              + ' · 累计 ' + fmtNumber(result.total_posts) + ' 帖'
              + ' · ' + fmtNumber(result.total_runs) + ' 次采集'
              + (result.first_seen ? ' · 首次 ' + result.first_seen : '')
              + (result.last_seen ? ' · 最近 ' + result.last_seen : '')
              + (lastRun.finished_at
                ? ' · 最近一次新增 ' + fmtNumber(lastRun.new_posts)
                  + ' / 状态 ' + (lastRun.status || '-') : '');
            contentHost.replaceChildren();
            contentHost.appendChild(section(
              '最近采集批次', ['完成时间', '频道', '抓取', '去重', '新增', '状态'],
              result.runs || [], '暂无采集批次。',
              function (row) {
                return [row.finished_at, row.channels, num(row.raw_total),
                  num(row.unique_total), num(row.new_posts), row.status || '-'];
              }, [2, 3, 4]));
            contentHost.appendChild(section(
              '超话指标快照', ['时间', '签到', '分类排名', '帖子数', '粉丝数'],
              result.snapshots || [], '暂无指标快照。',
              function (row) {
                return [row.captured_at, row.checkin, row.category,
                  row.post_count, row.fans];
              }, []));
            contentHost.appendChild(section(
              '每日新增', ['日期', '新增帖子'], result.daily_new || [],
              '暂无每日新增数据。',
              function (row) { return [row.day, num(row.count)]; }, [1]));
            contentHost.appendChild(section(
              '热门帖子（按点赞）', ['作者', '时间', '内容', '赞', '评论', '转发', '链接'],
              result.top_posts || [], '暂无帖子数据。',
              function (row) {
                return [row.author, row.dt, row.text, num(row.likes),
                  num(row.comments), num(row.reposts),
                  row.url ? h('a', { href: row.url, target: '_blank',
                    rel: 'noopener noreferrer' }, '打开') : '-'];
              }, [3, 4, 5]));
            contentHost.appendChild(section(
              '增长榜（多次采集的点赞增幅）',
              ['作者', '时间', '内容', '最少赞', '最多赞', '采集次数'],
              result.growth || [], '暂无多次采集的帖子。',
              function (row) {
                return [row.author, row.dt, row.text, num(row.min_likes),
                  num(row.max_likes), num(row.captures)];
              }, [3, 4, 5]));
          }).catch(function (error) {
            if (currentChaohua() && sequence === historyRequest) setError(contentHost, error, load);
          });
      }

      load();
    }).catch(function (error) {
      if (currentChaohua()) setError(root, error, function () { renderWeiboChaohua(root); });
    });
  }

  function buildParserPlatformRange(kind, options, changed) {
    state.parserPlatforms = state.parserPlatforms || {};
    var saved = state.parserPlatforms[kind];
    var checks = [];
    var row = h('div', { class: 'toolbar', style: 'margin-top:8px' },
      h('span', { class: 'muted small' }, '平台范围'));
    (options || []).forEach(function (item) {
      var check = h('input', { type: 'checkbox', value: item.key,
        checked: !Array.isArray(saved) || saved.indexOf(item.key) >= 0 });
      checks.push(check);
      check.addEventListener('change', function () {
        state.parserPlatforms[kind] = selected();
        changed();
      });
      row.appendChild(h('label', { class: 'check' }, check, item.label));
    });
    function selected() {
      return checks.filter(function (check) { return check.checked; })
        .map(function (check) { return check.value; });
    }
    return { element: row, selected: selected,
      setBusy: function (busy) {
        checks.forEach(function (check) { check.disabled = busy; });
      } };
  }

  function renderTickets(root) {
    var model = state.tickets, view = {}, picker = null, expiryTimer;
    model.view = view;
    function current() { return state.route === 'tickets' && model.view === view && root.isConnected; }
    function busy() { return !!model.activity; }
    var input = h('input', { class: 'input grow', value: model.text, style: 'min-width:0;width:100%',
      'aria-label': '票务链接或关键词', placeholder: '票务链接或关键词（留空搜索封茗囧菌）' });
    var scope = h('select', { class: 'select', 'aria-label': '票务查询范围' },
      h('option', { value: 'all' }, '所有（含历史）'), h('option', { value: 'recent' }, '近期（在售）'));
    scope.value = model.scope;
    var parse = h('button', { class: 'btn primary', type: 'button' }, '获取');
    var details = h('button', { class: 'btn', type: 'button' }, '获取所选详情');
    var exportButton = h('button', { class: 'btn', type: 'button', title: '补齐所选演出的详情，将 JSON 和图片保存到服务端票务演出目录' }, '入库');
    var clear = h('button', { class: 'btn', type: 'button' }, '清除选择');
    var more = h('details', { class: 'small' },
      h('summary', { style: 'cursor:pointer' }, '更多操作'),
      h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' }, details, clear));
    var count = h('span', { class: 'small', 'aria-live': 'polite' });
    var status = h('div', { class: 'small', role: 'status', style: 'margin-top:8px;overflow-wrap:anywhere' });
    var platforms = h('div'), progress = h('div', { style: 'margin-top:12px' });
    var results = h('div', { style: 'margin-top:12px' }), outcome = h('div', { style: 'margin-top:12px' });
    var archives = h('div', { style: 'margin-top:12px' });
    root.replaceChildren(h('div', { class: 'card' },
      h('div', { class: 'toolbar', style: 'flex-wrap:wrap' },
        h('label', { class: 'small', style: 'flex:1;min-width:180px' }, '链接 / 关键词', input), scope, parse, exportButton),
      platforms, status, progress),
      results, outcome, archives);

    function platformsMatch() {
      return !!picker && !!model.snapshot && JSON.stringify(picker.selected()) === JSON.stringify(model.snapshot.platforms);
    }
    function usable() {
      return !!model.snapshot && !model.snapshot.invalidReason && Date.now() < model.snapshot.expiresAt && platformsMatch();
    }
    function invalidate(message) {
      if (model.snapshot) model.snapshot.invalidReason = message;
      model.selected.clear(); model.notice = model.snapshot ? message : ''; refresh();
    }
    function sync() {
      if (!current()) return;
      var locked = busy(), selectedPlatforms = picker ? picker.selected() : [];
      parse.disabled = locked || !selectedPlatforms.length; input.disabled = locked; scope.disabled = locked;
      if (picker) picker.setBusy(locked);
      var allowed = usable() && model.selected.size > 0 && model.selected.size <= 30;
      details.disabled = locked || !allowed; exportButton.disabled = locked || !allowed;
      clear.disabled = locked || !model.selected.size;
      count.textContent = '已选 ' + model.selected.size + ' 场 · 每次最多 30 场 · 跨页保留选择';
      if (!locked) {
        var snapshot = model.snapshot;
        status.textContent = model.notice || (snapshot && snapshot.invalidReason)
          || (snapshot && Date.now() >= snapshot.expiresAt ? '本次结果已过期，请重新获取后再选择。'
            : snapshot && !platformsMatch() ? '平台范围已变化，请重新获取。'
            : snapshot ? '勾选演出后点「入库」，详情、图片和 JSON 会保存到服务端。'
            : '');
      }
      if (expiryTimer) clearTimeout(expiryTimer);
      if (model.snapshot && Date.now() < model.snapshot.expiresAt) expiryTimer = setTimeout(function () {
        if (current()) refresh();
      }, Math.min(2147483647, model.snapshot.expiresAt - Date.now() + 20));
    }
    function label(key, value) {
      return h('div', { class: 'small', style: 'margin-top:6px;overflow-wrap:anywhere;white-space:pre-wrap' },
        h('span', { class: 'muted' }, key + '：'), value == null || value === '' ? '—' : String(value));
    }
    function title(row) {
      var value = row.title || row.event_id || '未命名演出';
      var link;
      try { link = new URL(row.url); } catch (_error) { link = null; }
      if (link && link.protocol === 'https:' && !link.username && !link.password && (!link.port || link.port === '443')
          && /(^|[.])(damai[.]cn|showstart[.]com|bilibili[.]com)$/.test(link.hostname))
        return h('a', { href: row.url, target: '_blank', rel: 'noopener noreferrer' }, value);
      return value;
    }
    function drawResults() {
      results.replaceChildren();
      var snapshot = model.snapshot;
      if (!snapshot) return;
      var columns = [{ key: 'title', label: '演出名称' }, { key: 'time', label: '演出时间' }, { key: 'platform_label', label: '平台' }];
      var toolbar = h('div', { class: 'toolbar', style: 'flex-wrap:wrap;margin-bottom:8px' });
      toolbar.appendChild(h('span', { class: 'row-title' }, '演出列表 · ' + snapshot.events.length + ' 场'));
      if (snapshot.events.length) {
        var sort = h('select', { class: 'select', 'aria-label': '演出排序', disabled: busy() },
          h('option', { value: '' }, '默认顺序'));
        columns.forEach(function (column) {
          sort.appendChild(h('option', { value: column.key + ':asc' }, column.label + ' ↑'));
          sort.appendChild(h('option', { value: column.key + ':desc' }, column.label + ' ↓'));
        });
        sort.value = model.order ? model.order + (model.asc ? ':asc' : ':desc') : '';
        sort.addEventListener('change', function () {
          var parts = sort.value.split(':');
          model.order = parts[0]; model.asc = parts[1] !== 'desc'; model.page = 1; drawResults();
        });
        toolbar.appendChild(sort);
        toolbar.appendChild(count);
        toolbar.appendChild(more);
      }
      results.appendChild(toolbar);
      if (snapshot.complete === false) results.appendChild(h('div', { class: 'small', style: 'margin-bottom:8px' },
        '部分平台结果尚未完整核实；下方仅显示本次已返回的演出。'));
      if (snapshot.cache_error) results.appendChild(h('div', { class: 'small', style: 'margin-bottom:8px' }, snapshot.cache_error));
      if (!snapshot.events.length) { results.appendChild(empty(snapshot.query_state === 'unknown'
        ? '本次平台响应未能核实，不能判断为没有演出。请稍后重新获取。' : '所选平台未返回匹配演出，可调整关键词后重新获取。')); return; }
      var rows = sortRows(snapshot.events, columns, model), pages = Math.max(1, Math.ceil(rows.length / 20));
      model.page = Math.min(pages, Math.max(1, model.page));
      var visible = rows.slice((model.page - 1) * 20, model.page * 20);
      var selectPage = h('input', { type: 'checkbox', 'aria-label': '选择本页演出', disabled: busy() || !usable(),
        checked: visible.length > 0 && visible.every(function (row) { return model.selected.has(row.row_id); }) });
      selectPage.addEventListener('change', function () {
        if (busy() || !usable()) return;
        var next = new Set(model.selected);
        visible.forEach(function (row) { if (selectPage.checked) next.add(row.row_id); else next.delete(row.row_id); });
        if (next.size > 30) { model.notice = '整页选择会超过 30 场，请逐场勾选或清除部分选择。'; refresh(); return; }
        model.selected = next; model.notice = ''; refresh();
      });
      results.appendChild(h('label', { class: 'check', style: 'margin-bottom:8px' }, selectPage, '选择本页演出'));
      var grid = h('div', { class: 'grid cols-2' });
      visible.forEach(function (row) {
        var check = h('input', { type: 'checkbox', 'aria-label': '选择演出 ' + (row.title || row.event_id),
          checked: model.selected.has(row.row_id), disabled: busy() || !usable() });
        check.addEventListener('change', function () {
          if (busy() || !usable()) return;
          if (check.checked && model.selected.size >= 30) { check.checked = false; model.notice = '每次最多选择 30 场，请先清除部分选择。'; sync(); return; }
          if (check.checked) model.selected.add(row.row_id); else model.selected.delete(row.row_id);
          model.notice = ''; sync(); selectPage.checked = visible.every(function (item) { return model.selected.has(item.row_id); });
        });
        grid.appendChild(h('article', { class: 'card', 'data-ticket-row': row.row_id, style: 'min-width:0' },
          h('label', { class: 'check', style: 'align-items:flex-start;overflow-wrap:anywhere;white-space:normal' }, check,
            h('span', { class: 'row-title', style: 'overflow-wrap:anywhere;min-width:0' }, title(row))),
          label('平台 / 城市', (row.platform_label || row.platform || '—') + ' / ' + (row.city || '—')),
          label('场馆', row.venue), label('演出时间', row.time), label('票价 / 状态', (row.price || '—') + ' / ' + (row.status || '—'))));
      });
      results.appendChild(grid);
      if (pages <= 1) return;
      var pagesHost = h('div', { class: 'toolbar', style: 'margin-top:8px;flex-wrap:wrap' });
      pager(pagesHost, model.page, pages, rows.length, function (number) { model.page = number; drawResults(); });
      results.appendChild(pagesHost);
    }
    function drawOutcome() {
      outcome.replaceChildren();
      var job = model.lastJob;
      if (!job || job.kind === 'tickets_parse') return;
      var result = job.result || {}, events = result.events || [];
      var box = h('div', { class: 'card', style: 'overflow-wrap:anywhere;min-width:0' },
        h('div', { class: 'row-title' }, job.kind === 'tickets_export' ? '入库回执' : '所选详情回执'),
        label('任务状态', job.status === 'done' ? '已完成' : job.status === 'cancelled' ? '已取消' : '失败'),
        label('逐项结果', '成功 ' + fmtNumber(result.ok) + ' / ' + fmtNumber(result.total) + ' · 失败 ' + fmtNumber(result.failed) + ' · 未执行 ' + fmtNumber(result.unprocessed)));
      if (result.summary || job.error) box.appendChild(label('说明', result.summary || job.error));
      if (result.output && result.output.requires_check) box.appendChild(h('div', { class: 'error small', style: 'margin-top:8px;overflow-wrap:anywhere' },
        'JSON 写入结果未核实：' + (result.output.name || '本次输出') + '。请核对服务端「票务演出」目录，不要直接重试。'));
      else if (result.file) box.appendChild(label('JSON 输出', '票务演出 / ' + result.file));
      var receipts = result.receipts || [], receiptGrid = h('div', { class: 'grid cols-2', style: 'margin-top:8px' });
      var states = { complete: '已完成', failed: '失败', cancelled: '已取消', unprocessed: '未执行' };
      receipts.forEach(function (receipt) {
        var source = model.snapshot && model.snapshot.events.find(function (row) { return row.row_id === receipt.row_id; });
        var card = h('div', { class: 'card', 'data-ticket-receipt': receipt.row_id, style: 'min-width:0;overflow-wrap:anywhere' },
          h('div', { class: 'row-title' }, source && source.title || '演出 ' + (receipt.event_id || '—')),
          label('结果', states[receipt.state] || '未核实'),
          label('图片', '已保存 ' + fmtNumber(receipt.images_saved || (receipt.assets || {}).saved) + ' · 失败 ' + fmtNumber(receipt.images_failed || (receipt.assets || {}).failed)));
        if (receipt.error) card.appendChild(label('原因', receipt.error));
        if (receipt.folder || (receipt.assets || {}).folder) card.appendChild(label('相对目录', receipt.folder || receipt.assets.folder));
        if ((receipt.assets || {}).uncertain) card.appendChild(label('需要核对', '部分图片或旁车输出结果未核实，请检查相对目录；不会自动重试。'));
        receiptGrid.appendChild(card);
      });
      box.appendChild(receiptGrid);
      events.forEach(function (item) {
        var disclosure = h('details', { class: 'card', style: 'margin-top:8px;min-width:0' });
        disclosure.appendChild(h('summary', { class: 'row-title', style: 'cursor:pointer;overflow-wrap:anywhere' },
          (item.row || {}).title || '演出详情'));
        var loaded = false;
        disclosure.addEventListener('toggle', function () {
          if (!disclosure.open || loaded) return; loaded = true;
          Object.keys(item.detail || {}).forEach(function (key) {
            var value = item.detail[key];
            if (key === '演出介绍HTML' || value === '' || value == null || Array.isArray(value) && !value.length) return;
            if (typeof value === 'object') disclosure.appendChild(h('div', { style: 'margin-top:8px;min-width:0' },
              h('div', { class: 'small' }, key), h('pre', { class: 'job-log', style: 'white-space:pre-wrap;overflow-wrap:anywhere;max-height:320px' }, JSON.stringify(value, null, 2))));
            else disclosure.appendChild(label(key, value));
          });
        });
        box.appendChild(disclosure);
      });
      box.appendChild(label('保留范围', '已完成的图片和输出保留。失败、取消或未核实项请逐项核对，不会自动重新提交。'));
      outcome.appendChild(box);
    }
    function refresh() { if (!current()) return; sync(); drawResults(); drawOutcome(); }
    view.refresh = refresh;
    function settle(op, job) {
      if (model.activity !== op) return;
      model.activity = null; model.lastJob = job;
      var result = job.result || {};
      if (op.kind === 'parse' && job.status === 'done' && /^[a-f0-9]{32}$/.test(result.result_id || '')
          && Array.isArray(result.events) && Array.isArray(result.platforms)) {
        model.snapshot = Object.assign({}, result, { expiresAt: Date.now() + Number(result.expires_in || 0) * 1000 });
        model.selected.clear(); model.page = 1; model.notice = '';
      } else model.notice = result.summary || (job.status === 'cancelled' ? '票务任务已取消，已完成部分保留，请核对回执。'
        : job.status === 'error' ? '票务任务失败：' + (job.error || '请核对结果后重试。') : '所选演出任务已完成，请核对回执。');
      if (model.view && model.view.refresh) model.view.refresh();
    }
    function attach(op) {
      if (!current() || model.activity !== op || !op.job || view.attached === op) return;
      view.attached = op; status.textContent = '正在读取同一票务任务的进度…';
      watchJob(progress, op.job, null, { cancelable: true, clearPollErrorOnSuccess: true,
        preserveCancelledProgress: true, preserveErrorProgress: true,
        onPollError: function () {
          if (!current() || model.activity !== op) return;
          view.attached = null;
          status.replaceChildren('任务状态读取失败；不会重新提交。', h('button', { class: 'btn mini', type: 'button',
            onclick: function () { attach(op); } }, '重新读取票务任务'));
        }, onSettled: function (job) { settle(op, job); } });
    }
    view.attach = attach;
    function start(kind) {
      if (busy() || !picker || !picker.selected().length) return;
      var payload;
      if (kind === 'parse') {
        payload = { text: input.value.trim(), scope: scope.value, platforms: picker.selected() };
        model.snapshot = null; model.selected.clear(); model.page = 1;
      } else {
        if (!usable() || !model.selected.size || model.selected.size > 30) { sync(); return; }
        payload = { result_id: model.snapshot.result_id, row_ids: Array.from(model.selected), platforms: model.snapshot.platforms.slice() };
      }
      var op = { kind: kind, phase: 'submitting', job: '' };
      model.activity = op; model.notice = ''; refresh();
      status.textContent = '正在提交票务任务；不会自动重发…';
      post('/api/tickets/' + kind, payload).then(function (result) {
        if (model.activity !== op) return;
        if (!result || !/^[a-f0-9]{12}$/.test(result.job || '')) throw new Error('未取得可读取的任务标识，请先核对服务端状态。');
        op.job = result.job; op.phase = 'running';
        if (model.view && model.view.attach) model.view.attach(op);
      }).catch(function (error) {
        if (model.activity !== op) return;
        model.activity = null; model.notice = '提交结果未核实：' + error.message + '。请先核对服务端状态，不要直接重发。';
        if (model.snapshot && kind === 'export') model.snapshot.invalidReason = '入库提交结果未核实，请先核对服务端目录，再重新获取。';
        if (model.view && model.view.refresh) model.view.refresh();
      });
    }
    input.addEventListener('keydown', function (event) {
      if (event.key === 'Enter' && !event.isComposing && !event.repeat) { event.preventDefault(); start('parse'); }
    });
    parse.addEventListener('click', function () { start('parse'); });
    details.addEventListener('click', function () { start('details'); });
    exportButton.addEventListener('click', function () { start('export'); });
    clear.addEventListener('click', function () { if (!busy()) { model.selected.clear(); model.notice = ''; refresh(); } });
    input.addEventListener('input', function () { model.text = input.value; invalidate('查询内容已变化，请重新获取后再选择。'); });
    scope.addEventListener('change', function () { model.scope = scope.value; invalidate('查询范围已变化，请重新获取后再选择。'); });

    function loadArchives() {
      setLoading(archives, '正在读取票务缓存与输出目录…');
      api('/api/tickets').then(function (data) {
        if (!current()) return;
        if (!picker) {
          picker = buildParserPlatformRange('tickets', data.platform_options, function () { invalidate('平台范围已变化，请重新获取后再选择。'); });
          picker.element.style.flexWrap = 'wrap';
          platforms.replaceChildren(picker.element);
        }
        archives.replaceChildren();
        var archive = h('details', { class: 'card', 'data-ticket-cache': 'true', style: 'min-width:0' },
          h('summary', { class: 'row-title', style: 'cursor:pointer' }, '解析缓存 · 仅供浏览 · ' + fmtNumber(data.total) + ' 场'));
        if (data.cache_error) archive.appendChild(label('读取状态', data.cache_error));
        if (data.saved_at) archive.appendChild(label('缓存时间', data.saved_at));
        (data.events || []).forEach(function (row) {
          archive.appendChild(h('div', { style: 'margin-top:8px;overflow-wrap:anywhere' },
            h('div', { class: 'row-title' }, title(row)), label('平台 / 城市', (row.platform || '—') + ' / ' + (row.city || '—')),
            label('场馆 / 时间', (row.venue || '—') + ' / ' + (row.show_time || '—'))));
        });
        if (!(data.events || []).length && !data.cache_error) archive.appendChild(empty('尚无缓存，可在上方获取演出。'));
        archives.appendChild(archive);
        var folders = h('details', { class: 'card', style: 'margin-top:12px;min-width:0' },
          h('summary', { class: 'row-title', style: 'cursor:pointer' }, '服务端票务输出 · ' + fmtNumber(data.folder_total) + ' 项'));
        (data.folders || []).forEach(function (row) { folders.appendChild(label(row.name || '输出',
          row.images == null ? '图片数未统计' : '图片 ' + fmtNumber(row.images))); });
        if (!(data.folders || []).length) folders.appendChild(empty('尚无可展示的输出；任务回执中的相对目录供核对。'));
        var reload = h('button', { class: 'btn', type: 'button', disabled: busy(),
          onclick: function () { if (!busy()) loadArchives(); } }, '刷新缓存与目录');
        folders.appendChild(reload); archives.appendChild(folders); refresh();
        if (model.activity && model.activity.job) attach(model.activity);
      }).catch(function (error) {
        if (current()) { setError(archives, error, loadArchives); model.notice = '票务平台与缓存信息未能读取，请重试。'; sync(); }
      });
    }
    refresh(); loadArchives();
    if (model.activity && model.activity.job) attach(model.activity);
  }

  function renderShoppingHub(root) {
    root.replaceChildren();
    var PLATFORMS = [['taobao', '淘宝商品'], ['douyin_shop', '抖音商城'],
      ['bili_shop', 'B站小店'], ['xianyu', '闲鱼商品']];
    var archiveSelect = h('select', { class: 'select', id: 'shopping-archive-platform',
      'aria-label': '已归档商品平台', onchange: function () { state.shopping.tab = archiveSelect.value; load(); } });
    PLATFORMS.forEach(function (item) { archiveSelect.appendChild(h('option', { value: item[0] }, item[1])); });
    archiveSelect.value = state.shopping.tab;
    var host = h('div');
    root.appendChild(buildShoppingParse(load));
    root.appendChild(h('div', { class: 'toolbar', style: 'margin-top:12px' },
      h('label', { for: 'shopping-archive-platform' }, '已归档商品'), archiveSelect));
    root.appendChild(host);

    function buildShoppingParse(reload) {
      var platformPicker = null;
      var platformHost = h('div');
      var platformHint = h('div', { class: 'muted small', style: 'margin-top:6px' }, '正在读取平台范围…');
      var input = h('textarea', {
        class: 'textarea', rows: '3', id: 'shopping-input',
        placeholder: '店铺 / 商品链接或分享文案；搜索闲鱼时输入关键词，如「封茗囧菌 周边」'
      });
      var btn = h('button', { class: 'btn primary', type: 'button', id: 'shopping-search-parse' }, '获取');
      var jobHost = h('div');
      var running = false;
      var exporting = false;
      var currentOutcome = {};
      var searchState = null;
      var selected = new Set();
      var resultView = window.createShoppingResultsView({
        h: h, outcome: currentOutcome, selected: selected, cycleSort: cycleSort, sortRows: sortRows,
        post: post, watchJob: watchJob, toast: toast, jobHost: jobHost, withToken: withToken,
        onExported: function () { if (resultHost.isConnected) reload(); },
        isBusy: function () { return running; },
        isAllowed: function (platform) { return !!platformPicker && platformPicker.selected().indexOf(platform) !== -1; },
        setBusy: function (busy) { running = busy; exporting = busy; sync(); },
        allRows: allXianyuRows,
        pagination: function () {
          var current = searchState && searchState.pages[searchState.page];
          return { page: searchState ? searchState.page : 1, pages: null, has_more: !!(current && current.has_more) };
        },
        onPage: goXianyuPage,
        onSave: saveXianyu
      });
      var resultHost = h('div', { style: 'margin-top:12px' }, resultView.element);
      function allXianyuRows() {
        if (!searchState) return currentOutcome.items || [];
        var rows = new Map();
        Object.keys(searchState.pages).forEach(function (number) {
          (searchState.pages[number].items || []).forEach(function (item) { rows.set(String(item.item_id), item); });
        });
        return Array.from(rows.values());
      }
      function eachXianyuRow(visit) {
        if (!searchState) { (currentOutcome.items || []).forEach(visit); return; }
        Object.keys(searchState.pages).forEach(function (number) { (searchState.pages[number].items || []).forEach(visit); });
      }
      function sync() {
        var platforms = platformPicker ? platformPicker.selected() : [];
        btn.disabled = running || !platforms.length;
        btn.textContent = running && !exporting ? '获取中…' : '获取';
        input.disabled = running;
        if (resultView) resultView.sync();
        if (platformPicker) {
          platformPicker.setBusy(running);
          platformHint.textContent = platforms.length
            ? '粘贴链接或输入闲鱼关键词'
            : '请至少勾选一个平台';
        }
      }
      api('/api/tools/shopping/options').then(function (data) {
        platformPicker = buildParserPlatformRange('shopping', data.platform_options, function () {
          resultView.invalidate(); sync();
        });
        platformHost.replaceChildren(platformPicker.element); sync();
      }).catch(function (error) {
        platformHint.textContent = '读取平台范围失败：' + error.message + '，请刷新后重试';
      });
      sync();

      function runShoppingJob(path, payload, action, done) {
        function isXianyuJob(job) {
          return job.kind === 'shopping_xianyu_save' || !!(job.result && job.result.platform === 'xianyu');
        }
        function restoreXianyuResult() {
          // A failed replacement request must not strand the last successful
          // search or its cross-page selection. Other export snapshots remain
          // invalidated when input changes; they are never revived here.
          if (currentOutcome.platform === 'xianyu') resultView.setOutcome(currentOutcome, true);
        }
        running = true;
        jobHost.replaceChildren(h('div', { class: 'muted small', role: 'status' }, action + '任务提交中…')); sync();
        post(path, payload).then(function (result) {
          watchJob(jobHost, result.job, function (job) {
            running = false; done(job.result || {}); sync();
          }, {
            cancelable: true, indeterminate: true,
            preserveCancelledProgress: isXianyuJob, preserveErrorProgress: isXianyuJob,
            clearPollErrorOnSuccess: true,
            onPollError: function (_error, retry) { setTimeout(retry, 1000); },
            onSettled: function (job) {
              if (job.status === 'error' || job.status === 'cancelled') {
                if (job.kind === 'shopping_xianyu_save' && mergeXianyuSaved(job.result || {})) reload();
                restoreXianyuResult();
              }
              running = false; sync();
              if (job.status === 'error') toast(action + '失败：' + (job.error || '请重试'), 'error');
              if ((job.status === 'cancelled' || job.status === 'error') && isXianyuJob(job) && job.result && job.result.summary) {
                jobHost.appendChild(h('div', { class: 'muted small', role: 'status' }, job.result.summary));
              }
            }
          });
        }).catch(function (error) {
          restoreXianyuResult(); running = false; sync();
          jobHost.replaceChildren(h('div', { class: 'muted small', role: 'status' }, action + '任务提交失败：' + error.message));
          toast(action + '失败：' + error.message, 'error');
        });
      }
      function showResult(outcome) {
        currentOutcome = outcome;
        searchState = outcome.platform === 'xianyu' && outcome.kind === 'search'
          ? { keyword: outcome.keyword, page: outcome.page || 1, pages: {} } : null;
        if (searchState) searchState.pages[searchState.page] = outcome;
        resultView.setOutcome(outcome);
        toast(outcome.summary || '已完成', outcome.failures && outcome.failures.length ? 'warning' : 'success');
        reload();
      }
      function goXianyuPage(number) {
        if (running || !searchState || !platformPicker || platformPicker.selected().indexOf('xianyu') === -1) return;
        function display(outcome) {
          searchState.pages[number] = outcome; searchState.page = number;
          currentOutcome = outcome; resultView.setOutcome(outcome, true); sync();
        }
        if (searchState.pages[number]) { display(searchState.pages[number]); return; }
        runShoppingJob('/api/tools/shopping/xianyu/search', {
          platforms: platformPicker.selected(), text: searchState.keyword, limit: 30, page: number
        }, '抓取闲鱼第 ' + number + ' 页', display);
      }
      function saveXianyu(items) {
        if (running || !platformPicker || platformPicker.selected().indexOf('xianyu') === -1) return;
        runShoppingJob('/api/tools/shopping/xianyu/save', {
          platforms: platformPicker.selected(),
          items: items.map(function (item) { return { item_id: item.item_id || '', url: item.url || '' }; })
        }, '入库', function (outcome) {
          mergeXianyuSaved(outcome);
          resultView.setOutcome(currentOutcome, true);
          var failure = (outcome.failures || [])[0];
          toast((outcome.summary || '已保存到闲鱼商品目录') + (failure ? '；' + failure.error : ''),
            outcome.failed || outcome.cancelled ? 'warning' : 'success');
          reload();
        });
      }
      function mergeXianyuSaved(outcome) {
        var changed = false;
        (outcome.items || []).forEach(function (saved) {
          if (!saved.item_id) return;
          eachXianyuRow(function (item) {
            if (String(item.item_id) === String(saved.item_id)) {
              Object.assign(item, saved); changed = true;
              if (saved.saved === true) selected.delete(String(item.item_id || item.url));
            }
          });
        });
        return changed;
      }
      btn.addEventListener('click', function () {
        if (running || !platformPicker || !platformPicker.selected().length) return;
        if (!input.value.trim()) { toast('请粘贴链接或分享文案', 'warning'); return; }
        resultView.invalidate('正在获取商品…');
        var text = input.value.trim();
        var isXianyuLink = /(?:https?:\/\/)?(?:www\.|h5\.m\.)?goofish\.com(?:[/:?\s]|$)|https?:\/\/2\.taobao\.com\/item|https?:\/\/h5\.m\.taobao\.com\/app\/idleFish-F2e\//i.test(text);
        if (platformPicker.selected().indexOf('xianyu') !== -1 && !isXianyuLink &&
            !/(?:taobao\.com|tmall\.com|tb\.cn|douyin\.com|jinritemai\.com|b23\.tv|bilibili\.com)/i.test(text) && !/^\d{3,}$/.test(text)) {
          runShoppingJob('/api/tools/shopping/xianyu/search', {
            platforms: platformPicker.selected(), text: text, limit: 30, page: 1
          }, '获取闲鱼', showResult); return;
        }
        runShoppingJob('/api/tools/shopping/parse', { platforms: platformPicker.selected(), text: text }, '获取', showResult);
      });
      input.addEventListener('input', function () { resultView.invalidate(); });
      return h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('label', { class: 'row-title', for: 'shopping-input' }, '链接 / 闲鱼关键词'), input, platformHost, platformHint,
        h('div', { class: 'toolbar', style: 'margin-top:8px' }, h('span', { style: 'flex:1' }), btn), resultHost, jobHost);
    }

    function preview(kind, rel) {
      var overlay = h('div', { class: 'preview-overlay' });
      overlay.addEventListener('click', function (event) {
        if (event.target === overlay) overlay.remove();
      });
      overlay.appendChild(h('div', { class: 'preview-box' },
        h('div', { class: 'preview-caption' },
          h('span', null, rel),
          h('button', {
            class: 'btn mini', type: 'button',
            onclick: function () { overlay.remove(); }
          }, '关闭')),
        h('div', { class: 'preview-body' },
          h('img', {
            alt: '',
            src: '/api/tools/artifacts/preview?kind='
              + encodeURIComponent(kind) + '&rel=' + encodeURIComponent(rel)
              + '&token=' + encodeURIComponent(token)
          }))));
      document.body.appendChild(overlay);
    }

    function load() {
      var kind = state.shopping.tab;
      setLoading(host, '正在读取商品目录…');
      api('/api/tools/artifacts?kind=' + encodeURIComponent(kind))
        .then(function (data) {
          host.replaceChildren();
          var groups = data.groups || [];
          host.appendChild(h('div', {
            class: 'muted small', style: 'margin-bottom:8px'
          }, '共 ' + groups.length + ' 组 · ' + fmtNumber(data.total)
            + ' 个文件 · 只读'));
          if (!groups.length) {
            host.appendChild(empty(data.note || '暂无商品目录。'));
            return;
          }
          groups.forEach(function (group) {
            var card = h('div', { class: 'card', style: 'margin-bottom:12px' });
            card.appendChild(h('div', { class: 'toolbar' },
              h('span', { class: 'row-title' }, group.name),
              h('span', { class: 'muted small' },
                fmtNumber(group.total) + ' 个文件 · 图片 '
                + fmtNumber(group.images))));
            var list = h('div', { class: 'artifact-list' });
            (group.files || []).slice(0, 30).forEach(function (file) {
              var actions = [];
              if (file.is_image) {
                actions.push(h('button', {
                  class: 'btn mini', type: 'button',
                  onclick: function () { preview(kind, file.rel); }
                }, '预览'));
              }
              actions.push(h('a', {
                class: 'btn mini',
                href: '/api/tools/artifacts/file?kind='
                  + encodeURIComponent(kind) + '&rel='
                  + encodeURIComponent(file.rel) + '&token='
                  + encodeURIComponent(token)
              }, '下载'));
              list.appendChild(h('div', { class: 'artifact-row' },
                h('span', { class: 'artifact-name', title: file.rel },
                  file.name),
                h('span', { class: 'muted small' }, fmtBytes(file.size)),
                actions));
            });
            card.appendChild(list);
            if (group.total > 30) {
              card.appendChild(h('div', {
                class: 'muted small', style: 'margin-top:6px'
              }, '仅显示前 30 个文件，共 ' + fmtNumber(group.total) + ' 个。'));
            }
            host.appendChild(card);
          });
        }).catch(function (error) {
          setError(host, error, load);
        });
    }
    load();
  }

  function buildPlaylistTools(reportDir) {
    var eventInput = h('input', {
      class: 'input', type: 'search', list: 'musicPlaylistEvents',
      'aria-label': '活动', autocomplete: 'off',
      placeholder: '搜索或选择线下活动', style: 'flex:1;min-width:160px'
    });
    var eventOptions = h('datalist', { id: 'musicPlaylistEvents' });
    var nameInput = h('input', {
      class: 'input', type: 'text', 'aria-label': '歌单名称',
      placeholder: '输入歌单名称，可修改或删除默认前缀',
      style: 'flex:1;min-width:160px', maxlength: '60'
    });
    var platformHost = h('div', { class: 'toolbar' });
    var includeUncertain = h('input', { type: 'checkbox' });
    var previewBtn = h('button', { class: 'btn primary', type: 'button' }, '预览匹配');
    var applyBtn = h('button', {
      class: 'btn', type: 'button', disabled: true
    }, '创建歌单');
    var jobHost = h('div');
    var resultHost = h('div');
    var boxes = [];
    var events = [];
    var selectedEvent = null;
    var capabilitiesReady = false;
    var previewId = '';
    var previewData = null;
    var busy = false;
    // 预览结果表的逐首勾选（行对象 + 复选框），写入时换算成 平台 → 序号列表
    var selectionCells = [];
    var selectionLabel = null;

    function selectionCount() {
      return selectionCells.filter(function (entry) {
        return entry.row.selectable && entry.box.checked;
      }).length;
    }

    function collectSelection() {
      var out = {};
      selectionCells.forEach(function (entry) {
        var row = entry.row;
        if (!(row.platform in out)) out[row.platform] = [];
        if (row.selectable && entry.box.checked) out[row.platform].push(row.index);
      });
      return out;
    }

    function refreshSelectionCount() {
      var count = selectionCount();
      if (selectionLabel) {
        selectionLabel.textContent = '已勾选 ' + count + ' 首';
      }
      applyBtn.disabled = busy || !previewId || count <= 0;
      return count;
    }

    function eventLabel(event) {
      return [event.name, event.date, event.city,
        event.song_count + ' 首'].filter(Boolean).join(' · ');
    }

    function invalidatePreview() {
      previewId = '';
      previewData = null;
      selectionCells = [];
      selectionLabel = null;
      includeUncertain.onchange = null;
      resultHost.replaceChildren();
      applyBtn.disabled = true;
    }

    function chooseEvent(event) {
      var changed = !selectedEvent
        || String(selectedEvent.row_no) !== String(event.row_no);
      selectedEvent = event;
      eventInput.value = eventLabel(event);
      eventInput.title = eventInput.value;
      if (changed) {
        nameInput.value = event.default_playlist_name || '';
        invalidatePreview();
      }
    }

    function clearEvent() {
      selectedEvent = null;
      eventInput.title = '';
      nameInput.value = '';
      invalidatePreview();
    }

    function resolveEvent(allowSearch) {
      var text = eventInput.value.trim();
      var match = events.find(function (event) {
        return eventLabel(event) === text;
      });
      if (!match && allowSearch && text) {
        var query = text.toLocaleLowerCase();
        match = events.find(function (event) {
          return eventLabel(event).toLocaleLowerCase().indexOf(query) >= 0;
        });
      }
      if (match) chooseEvent(match);
      else clearEvent();
    }

    function setBusy(value) {
      busy = value;
      eventInput.disabled = busy || !events.length;
      nameInput.disabled = busy;
      includeUncertain.disabled = busy;
      boxes.forEach(function (item) {
        item.box.disabled = busy || !item.row.supports_create || !item.row.available;
      });
      previewBtn.disabled = busy || !capabilitiesReady || !events.length;
      refreshSelectionCount();
    }

    eventInput.addEventListener('input', function () {
      if (!busy) resolveEvent(false);
    });
    eventInput.addEventListener('change', function () {
      if (!busy) resolveEvent(false);
    });
    eventInput.addEventListener('keydown', function (event) {
      if (event.key === 'Enter' && !busy) {
        event.preventDefault();
        resolveEvent(true);
      }
    });
    nameInput.addEventListener('input', invalidatePreview);
    setBusy(false);

    api('/api/music-playlist/platforms').then(function (data) {
      events = data.events || [];
      nameInput.maxLength = Number(data.playlist_name_max_length) || 60;
      events.forEach(function (event) {
        eventOptions.appendChild(h('option', { value: eventLabel(event) }));
      });
      if (events.length) chooseEvent(events[0]);
      else eventInput.placeholder = '本地没有线下活动快照，请先同步活动数据';
      (data.platforms || []).forEach(function (row) {
        var box = h('input', { type: 'checkbox' });
        var ok = row.supports_create && row.available;
        box.disabled = !ok;
        if (ok && (row.platform === 'netease' || row.platform === 'qq'
                   || row.platform === 'kugou')) {
          box.checked = true;
        }
        var label = h('label', {
          class: 'muted small', title: row.note || ''
        }, box, ' ' + row.name);
        boxes.push({ row: row, box: box });
        platformHost.appendChild(label);
      });
      capabilitiesReady = true;
      setBusy(busy);
    }).catch(function (error) {
      platformHost.appendChild(h('span', { class: 'muted small' },
        '平台能力读取失败：' + error.message));
    });

    function payload() {
      return {
        source: { kind: 'event', row_no: selectedEvent ? selectedEvent.row_no : null },
        name: nameInput.value,
        platforms: boxes.filter(function (item) {
          return item.box.checked && item.row.supports_create && item.row.available;
        }).map(function (item) { return item.row.platform; })
      };
    }

    function renderPreview(data) {
      previewData = data;
      previewId = data.preview_id || '';
      applyBtn.disabled = !previewId || !(data.chosen > 0);
      var planRows = (data.plans || []).map(function (plan) {
        var counts = plan.counts || {};
        return h('div', { class: 'muted small' },
          plan.platform_name + '：可写入 ' + (counts.matched || 0) + ' 首'
          + '（待确认 ' + (counts.uncertain || 0) + '、未找到 '
          + (counts.missing || 0) + '、重复 ' + (counts.duplicate || 0) + '）');
      });
      selectionCells = [];
      selectionLabel = h('span', { class: 'muted small' });
      function setAll(mode) {
        selectionCells.forEach(function (entry) {
          if (!entry.row.selectable) return;
          if (mode === 'all') entry.box.checked = true;
          else if (mode === 'matched') {
            entry.box.checked = entry.row.status === 'matched';
          } else entry.box.checked = false;
        });
        refreshSelectionCount();
      }
      includeUncertain.onchange = function () {
        // 顶部开关同步到结果表：勾上＝待确认整批写入，取消＝回到只写已匹配
        setAll(includeUncertain.checked ? 'all' : 'matched');
      };
      var body = h('tbody');
      (data.rows || []).forEach(function (row) {
        var box = h('input', {
          type: 'checkbox',
          checked: !!row.selected,
          disabled: !row.selectable,
          title: row.selectable
            ? '勾选＝写入这首歌，取消勾选＝这次跳过'
            : '未找到平台曲目或重复，无法写入'
        });
        box.addEventListener('change', refreshSelectionCount);
        if (row.selectable) selectionCells.push({ row: row, box: box });
        body.appendChild(h('tr', null,
          h('td', { class: 'num' }, box),
          h('td', null, h('span', { class: 'badge' }, row.platform_name)),
          h('td', { class: 'num' }, row.index),
          h('td', { class: 'ellipsis' }, row.source_title || '-'),
          h('td', { class: 'ellipsis' }, row.source_artist || '-'),
          h('td', null, row.state),
          h('td', { class: 'ellipsis' }, row.target_name || '-'),
          h('td', { class: 'ellipsis' }, row.target_artist || '-'),
          h('td', { class: 'num' }, row.score === null ? '-' : row.score)));
      });
      refreshSelectionCount();
      resultHost.replaceChildren(
        h('div', { style: 'margin-top:10px' },
          h('div', { class: 'row-title', style: 'margin-bottom:6px' },
            data.source + ' · ' + data.matched + '/' + data.total + ' 首可写入'),
          planRows,
          h('div', { class: 'toolbar', style: 'margin-top:8px' },
            selectionLabel,
            h('span', { style: 'flex:1' }),
            h('button', {
              class: 'btn small', type: 'button',
              onclick: function () { setAll('all'); }
            }, '全选'),
            h('button', {
              class: 'btn small', type: 'button',
              onclick: function () { setAll('matched'); }
            }, '选匹配'),
            h('button', {
              class: 'btn small', type: 'button',
              onclick: function () { setAll('none'); }
            }, '清除')),
          h('div', { class: 'table-wrap', style: 'margin-top:8px' },
            h('table', { class: 'db-table' }, h('thead', null, h('tr', null,
              h('th', { class: 'num' }, '写入'),
              h('th', null, '平台'), h('th', { class: 'num' }, '序号'),
              h('th', null, '来源歌曲'), h('th', null, '来源歌手'),
              h('th', null, '状态'), h('th', null, '匹配歌曲'),
              h('th', null, '匹配歌手'), h('th', { class: 'num' }, '相似度'))),
            body)),
          data.truncated ? h('div', { class: 'muted small' },
            '结果过多，仅显示前 ' + (data.rows || []).length
            + ' 行；未显示的行不会被勾选写入。') : null));
    }

    previewBtn.addEventListener('click', function () {
      if (busy) return;
      if (!selectedEvent) {
        toast('请先选择一场线下活动', 'warning');
        eventInput.focus();
        return;
      }
      if (!nameInput.value.trim()) {
        toast('请填写歌单名称', 'warning');
        nameInput.focus();
        return;
      }
      invalidatePreview();
      setBusy(true);
      previewBtn.textContent = '匹配中…';
      post('/api/tools/music-playlist/preview', payload()).then(function (result) {
        watchJob(jobHost, result.job, function (job) {
          var data = job.result || {};
          toast(data.summary || '预览完成', 'success');
          if (data.report) {
            jobHost.appendChild(h('div', { class: 'muted small' },
              '预览报告：' + data.report));
          }
          renderPreview(data);
        }, {
          cancelable: true,
          onSettled: function (job) {
            setBusy(false);
            previewBtn.textContent = '预览匹配';
            if (job.status === 'error') {
              toast('预览失败：' + (job.error || '请检查任务日志后重试'), 'error');
            }
          }
        });
      }).catch(function (error) {
        setBusy(false);
        previewBtn.textContent = '预览匹配';
        toast('预览失败：' + error.message, 'error');
      });
    });

    applyBtn.addEventListener('click', function () {
      if (busy || !previewId) return;
      var selection = collectSelection();
      if (selectionCount() <= 0) {
        toast('还没有勾选任何要写入的歌曲', 'warning');
        return;
      }
      var lines = (previewData.plans || []).map(function (plan) {
        var picked = (selection[plan.platform] || []).length;
        return plan.platform_name + '：勾选写入 ' + picked + ' 首';
      }).join('\n');
      var detail = '歌单名称：' + (previewData.name || '') + '\n' + lines
        + (boxes.some(function (item) {
          return item.row.platform === 'kugou' && item.box.checked;
        }) ? '\n\n酷狗云歌单需要有效登录状态，未登录时会跳过该平台。' : '')
        + '\n\n写完会把各平台歌单链接回填到腾讯文档「活动歌单_*」三列。'
        + '\n\n写入会在各平台创建同名歌单并逐首添加，确认继续？';
      if (!window.confirm(detail)) return;
      setBusy(true);
      applyBtn.textContent = '写入中…';
      post('/api/tools/music-playlist/apply', {
        preview_id: previewId,
        platforms: payload().platforms,
        include_uncertain: includeUncertain.checked,
        selection: collectSelection()
      }).then(function (result) {
        watchJob(jobHost, result.job, function (job) {
          var data = job.result || {};
          toast(data.summary || '写入完成', 'success');
          var list = h('div');
          (data.results || []).forEach(function (item) {
            list.appendChild(h('div', { class: 'muted small' },
              '· ' + (item.platform_name || item.platform) + '：'
              + (item.stopped
                ? item.stopped
                : '已添加 ' + (item.added || []).length + ' 首，失败 '
                  + (item.failed || []).length + ' 首，跳过 '
                  + (item.skipped || []).length + ' 首')));
          });
          var wbLabels = {
            written: '已写入', unchanged: '已是该链接',
            conflict: '已有其它链接', missing_column: '缺少目标列',
            unverified: '链接校验未通过', failed: '写入失败'
          };
          if (data.writeback) {
            var wb = data.writeback;
            if ((wb.items || []).length) {
              wb.items.forEach(function (item) {
                list.appendChild(h('div', { class: 'muted small' },
                  '· 活动歌单 ' + (item.column || item.platform) + '：'
                  + (wbLabels[item.status] || item.status || '')
                  + (item.message ? '（' + item.message + '）' : '')));
              });
            } else {
              list.appendChild(h('div', { class: 'muted small' },
                '· 活动歌单：' + (wb.message || '未回写')));
            }
          }
          if (data.report) {
            list.appendChild(h('div', { class: 'muted small' },
              '执行报告：' + data.report));
          }
          resultHost.replaceChildren(list);
          previewId = '';
        }, {
          cancelable: true,
          onSettled: function (job) {
            setBusy(false);
            applyBtn.disabled = true;
            applyBtn.textContent = '创建歌单';
            if (job.status === 'error') {
              toast('写入失败：' + (job.error || '请检查任务日志后重试'), 'error');
            }
          }
        });
      }).catch(function (error) {
        setBusy(false);
        applyBtn.textContent = '创建歌单';
        toast('写入失败：' + error.message, 'error');
      });
    });

    return h('div', { class: 'card', style: 'margin-bottom:12px' },
      h('div', { class: 'row-title' }, '生成预览与创建歌单'),
      h('div', { class: 'toolbar', style: 'margin-top:8px' },
        h('span', { class: 'muted small' }, '来源'),
        h('span', { class: 'muted small' }, '线下活动曲目'),
        h('span', { class: 'muted small' }, '活动'), eventInput, eventOptions),
      h('div', { class: 'toolbar', style: 'margin-top:8px' },
        h('span', { class: 'muted small' }, '歌单名称'), nameInput),
      h('div', { class: 'toolbar', style: 'margin-top:8px' },
        h('span', { class: 'muted small' }, '目标平台'), platformHost),
      h('div', { class: 'toolbar', style: 'margin-top:8px' },
        h('label', { class: 'muted small' }, includeUncertain,
          ' 同时加入待确认歌曲'),
        h('span', { style: 'flex:1' }),
        h('span', { class: 'muted small ellipsis', style: 'max-width:100%',
          title: reportDir || '' }, '报告目录：' + (reportDir || '-')),
        previewBtn, applyBtn),
      resultHost, jobHost);
  }

  function renderMusicPlaylist(root) {
    var generation = ++playlistRenderGeneration;
    setLoading(root, '正在读取歌单报告…');
    api('/api/music-playlist').then(function (data) {
      if (!root.isConnected || state.route !== 'music_playlist' || generation !== playlistRenderGeneration) return;
      root.replaceChildren();
      root.appendChild(buildPlaylistTools(data.report_dir));
      var resumeHost = h('div'); root.appendChild(resumeHost);
      window.MaintenanceActions.mountResume(resumeHost, {
        h: h, api: api, post: post, watchJob: watchJob,
        cycleSort: cycleSort, sortRows: sortRows, columnTools: columnTools
      });
      var reports = data.reports || [];
      var previewHost = h('div', { style: 'margin-top:12px' });
      var card = h('div', { class: 'card' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '本地报告 · ' + fmtNumber(data.total) + ' 个'));
      if (!reports.length) {
        card.appendChild(empty('暂无报告。桌面端生成预览后会写入报告目录。'));
      } else {
        var body = h('tbody');
        reports.forEach(function (row) {
          body.appendChild(h('tr', null,
            h('td', { class: 'ellipsis' }, row.name),
            h('td', null, row.kind),
            h('td', { class: 'num' }, fmtBytes(row.size)),
            h('td', null, row.mtime),
            h('td', null, h('button', {
              class: 'btn mini', type: 'button',
              onclick: function () { loadReport(row.name); }
            }, '查看'))));
        });
        card.appendChild(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, h('tr', null,
            h('th', null, '文件'), h('th', null, '类型'),
            h('th', { class: 'num' }, '大小'), h('th', null, '时间'),
            h('th', null, ''))), body)));
      }
      root.appendChild(card);
      root.appendChild(previewHost);

      function loadReport(name) {
        setLoading(previewHost, '正在读取报告…');
        api('/api/music-playlist/report?name=' + encodeURIComponent(name))
          .then(function (result) {
            previewHost.replaceChildren(
              h('div', { class: 'card' },
                h('div', { class: 'row-title', style: 'margin-bottom:8px' },
                  result.name),
                h('pre', {
                  class: 'log-box', style: 'max-height:520px'
                }, result.text)));
          }).catch(function (error) {
            setError(previewHost, error, function () { loadReport(name); });
          });
      }
    }).catch(function (error) {
      if (!root.isConnected || state.route !== 'music_playlist' || generation !== playlistRenderGeneration) return;
      setError(root, error, function () { renderMusicPlaylist(root); });
    });
  }

  function buildMusicSearch() {
    var modeSel = h('select', { class: 'select', 'aria-label': '音乐模式' },
      h('option', { value: 'search' }, '关键词搜索'),
      h('option', { value: 'single' }, '单曲解析'),
      h('option', { value: 'playlist' }, '歌单解析'),
      h('option', { value: 'album' }, '专辑解析'),
      h('option', { value: 'artist' }, '歌手解析'));
    var platformSel = h('select', { class: 'select', 'aria-label': '音乐平台' },
      h('option', { value: 'all' }, '五平台对比'),
      h('option', { value: 'netease' }, '网易云音乐'),
      h('option', { value: 'qq' }, 'QQ 音乐'),
      h('option', { value: 'kugou' }, '酷狗音乐'),
      h('option', { value: 'kuwo' }, '酷我音乐'),
      h('option', { value: '5sing' }, '5sing 音乐'),
      h('option', { value: 'kugou_lite' }, '酷狗概念版'));
    var limitSel = h('select', { class: 'select', 'aria-label': '每平台条数' },
      h('option', { value: '10' }, '每个平台 10 首'),
      h('option', { value: '20', selected: 'selected' }, '每个平台 20 首'),
      h('option', { value: '30' }, '每个平台 30 首'));
    var keyword = h('input', {
      class: 'input', type: 'text', placeholder: '歌曲名 / 歌手 / 专辑关键词', 'aria-label': '歌曲关键词',
      style: 'flex:1;min-width:160px'
    });
    var searchBtn = h('button', { class: 'btn primary', type: 'button' }, '搜索');
    var qualitySel = h('select', { class: 'select', 'aria-label': '下载音质' },
      h('option', { value: 'highest' }, '最高可用'));
    var qualityCatalog = {};
    var entityDownloadPlatform = '';
    function refreshQualities() {
      var choices = qualityCatalog[isEntityMode() && entityDownloadPlatform || platformSel.value];
      if (!choices || !choices.length) return;
      var previous = qualitySel.value;
      qualitySel.replaceChildren();
      choices.forEach(function (choice) {
        qualitySel.appendChild(h('option', { value: choice.value }, choice.label));
      });
      if (choices.some(function (choice) { return choice.value === previous; })) {
        qualitySel.value = previous;
      }
    }
    platformSel.addEventListener('change', refreshQualities);
    api('/api/music-download/qualities').then(function (result) {
      qualityCatalog = result.platforms || {};
      refreshQualities();
    }).catch(function () {
      toast('音质列表读取失败，当前使用最高可用', 'warning');
    });
    var fallbackBox = h('input', { type: 'checkbox', checked: 'checked' });
    var coverBox = h('input', { type: 'checkbox', checked: 'checked' });
    var downloadBtn = h('button', {
      class: 'btn', type: 'button', disabled: true
    }, '下载选中（0）');
    var jobHost = h('div');
    var resultHost = h('div');
    var completeControl = null, entityControl = null, searchCard = null;
    var playbackHost = h('div');
    var playbackLoading = false;
    var playbackControl = window.createMusicPlaybackControl(playbackHost, {
      h: h, post: post, api: api, watchJob: watchJob, readBlob: readMusicPlaybackBlob,
      isBusy: function () { return busy; },
      onBusy: function (value) { playbackLoading = value; syncSelection(); }
    });
    var rows = [];
    var detailResult = null;
    var modeDrafts = { search: '', single: '', playlist: '', album: '', artist: '' };
    var previousMode = 'search';
    var selectedEntityId = '';
    var busy = false;
    var searchOrder = { order: '', asc: true };
    var exportControl = window.createMusicExportControl({
      h: h, post: post, watchJob: watchJob, jobHost: jobHost,
      isBusy: function () { return busy || playbackLoading; },
      setBusy: function (value) { busy = value; syncSelection(); },
      getSelectedIds: function () {
        return rows.filter(function (item) { return item.checked; })
          .map(function (item) { return item.row.export_id; });
      }
    });
    var downloadSettings = h('div', { class: 'toolbar', style: 'margin-top:8px' },
      qualitySel,
      h('label', { class: 'muted small' }, fallbackBox, ' 按平台规则自动换源'),
      h('label', { class: 'muted small' }, coverBox, ' 下载封面'),
      h('span', { style: 'flex:1' }), downloadBtn);

    function isSingle() { return modeSel.value === 'single'; }
    function isEntityMode() { return ['playlist', 'album', 'artist'].indexOf(modeSel.value) >= 0; }
    function isResolveMode() { return isSingle() || isEntityMode(); }
    function queryLabel() { return isResolveMode() ? '解析' : '搜索'; }
    function syncEntityPlatforms() {
      var five = Array.prototype.find.call(platformSel.options, function (option) {
        return option.value === '5sing';
      });
      if (five) five.disabled = modeSel.value === 'album';
      if (five && five.disabled && platformSel.value === '5sing') platformSel.value = 'netease';
    }

    function invalidateResult() {
      rows = [];
      detailResult = null;
      exportControl.setResult({ export_message: '' });
      renderRows();
    }
    function selectEntity(kind, id) {
      modeSel.value = kind;
      modeSel.dispatchEvent(new Event('change'));
      modeDrafts[kind] = String(id || '');
      keyword.value = modeDrafts[kind];
      selectedEntityId = modeDrafts[kind];
      searchBtn.click();
    }
    function selectSong(row) {
      if (busy || playbackLoading || !row || !row.song_id) return;
      var platform = String(row.platform || '');
      if (!Array.prototype.some.call(platformSel.options, function (option) {
        return option.value === platform && option.value !== 'all';
      })) return;
      modeSel.value = 'single';
      modeSel.dispatchEvent(new Event('change'));
      platformSel.value = platform;
      platformSel.dispatchEvent(new Event('change'));
      modeDrafts.single = String(row.song_id);
      keyword.value = modeDrafts.single;
      searchBtn.click();
    }

    modeSel.addEventListener('change', function () {
      modeDrafts[previousMode] = keyword.value;
      previousMode = modeSel.value;
      selectedEntityId = '';
      keyword.value = modeDrafts[previousMode];
      platformSel.options[0].disabled = isResolveMode();
      if (isResolveMode() && platformSel.value === 'all') platformSel.value = 'netease';
      syncEntityPlatforms();
      limitSel.hidden = isResolveMode();
      keyword.placeholder = isSingle() ? '所选平台的完整歌曲链接或歌曲 ID' :
        (isEntityMode() ? '官方链接、ID，或输入名称搜索候选' : '歌曲名 / 歌手 / 专辑关键词');
      keyword.setAttribute('aria-label', isSingle() ? '歌曲链接或 ID' :
        (isEntityMode() ? '链接、ID或名称' : '歌曲关键词'));
      searchBtn.textContent = queryLabel();
      refreshQualities();
      jobHost.replaceChildren();
      invalidateResult();
      updateCompletePanels();
    });
    platformSel.addEventListener('change', function () {
      selectedEntityId = '';
      if (isResolveMode()) { jobHost.replaceChildren(); invalidateResult(); }
      updateCompletePanels();
    });
    keyword.addEventListener('input', function () {
      selectedEntityId = '';
      if (isResolveMode() && detailResult) { jobHost.replaceChildren(); invalidateResult(); }
      updateCompletePanels();
    });

    function syncSelection() {
      var locked = busy || playbackLoading;
      var count = rows.filter(function (row) { return row.checked; }).length;
      downloadBtn.textContent = isSingle() ? '下载歌曲' : '下载选中（' + count + '）';
      downloadBtn.disabled = locked || !count;
      [searchBtn, modeSel, platformSel, keyword, limitSel, qualitySel, fallbackBox, coverBox].forEach(function (control) {
        control.disabled = locked;
      });
      resultHost.querySelectorAll('input,button').forEach(function (control) { control.disabled = locked; });
      exportControl.sync();
      if (completeControl) completeControl.refreshContext();
      if (entityControl) entityControl.refreshContext();
    }

    function renderRows() {
      downloadBtn.hidden = isEntityMode() || isSingle() && !rows.length;
      if (!isSingle()) downloadSettings.appendChild(downloadBtn);
      if (!rows.length && !(isEntityMode() && detailResult)) {
        resultHost.replaceChildren(empty(isSingle()
          ? '选择平台并输入完整歌曲链接或 ID，点「解析」查看歌曲信息。'
          : isEntityMode() ? '输入歌单、专辑或歌手链接 / ID，或输入名称搜索候选。'
          : '输入关键词后点「搜索」，勾选结果即可下载或导出信息。'));
        syncSelection();
        return;
      }
      if (isSingle()) {
        resultHost.replaceChildren(window.renderMusicSongDetail(h, detailResult),
          h('div', { class: 'toolbar music-search-actions' },
            h('button', { class: 'btn primary', type: 'button', onclick: function () { playbackControl.play(rows[0].row); } }, '播放歌曲'),
            exportControl.button, downloadBtn),
          exportControl.notice);
        syncSelection();
        return;
      }
      if (!rows.length && isEntityMode()) {
        resultHost.replaceChildren(window.renderMusicResolvedEntity(h, detailResult, selectEntity));
        syncSelection();
        return;
      }
      var body = h('tbody');
      var columns = [{ key: 'platform_name', label: '平台' }, { key: 'name', label: '歌名' },
        { key: 'singer', label: '歌手' }, { key: 'album', label: '专辑' }, { key: 'duration', label: '时长' }];
      sortRows(rows, columns, searchOrder).forEach(function (item) {
        var box = h('input', { type: 'checkbox', 'aria-label': '选择 ' + item.row.platform_name + ' ' + item.row.name });
        box.checked = item.checked;
        box.addEventListener('change', function () {
          item.checked = box.checked;
          syncSelection();
        });
        var songRow = h('tr', null,
          h('td', null, box),
          h('td', { title: item.row.platform_name }, h('span', { class: 'badge' }, item.row.platform_name)),
          h('td', { class: 'ellipsis', title: item.row.name }, item.row.name),
          h('td', { class: 'ellipsis', title: item.row.singer || '' }, item.row.singer || '-'),
          h('td', { class: 'ellipsis', title: item.row.album || '' }, item.row.album || '-'),
          h('td', { class: 'num' }, item.row.duration_text || '-'),
          h('td', null, h('button', { class: 'btn mini', type: 'button',
            'aria-label': '播放 ' + item.row.name, onclick: function () { playbackControl.play(item.row); } }, '播放')));
        songRow.addEventListener('dblclick', function (event) {
          if (event.button !== 0 || (event.target && event.target.closest &&
              event.target.closest('input,button,a,select,textarea,label,[role="button"]'))) return;
          selectSong(item.row);
        });
        body.appendChild(songRow);
      });
      var allBtn = h('button', { class: 'btn small', type: 'button' }, '全选');
      allBtn.addEventListener('click', function () {
        rows.forEach(function (row) { row.checked = true; });
        renderRows();
      });
      var noneBtn = h('button', { class: 'btn small', type: 'button' }, '反选');
      noneBtn.addEventListener('click', function () {
        rows.forEach(function (row) { row.checked = !row.checked; });
        renderRows();
      });
      var headers = h('tr', null, h('th', null));
      columns.forEach(function (column) {
        var header = h('th', { scope: 'col', tabindex: '0',
          'aria-sort': searchOrder.order === column.key ? (searchOrder.asc ? 'ascending' : 'descending') : 'none' }, column.label
          + (searchOrder.order === column.key ? (searchOrder.asc ? ' ↑' : ' ↓') : ''));
        var sort = function () { cycleSort(searchOrder, column.key); renderRows(); };
        header.addEventListener('click', sort);
        header.addEventListener('keydown', function (event) {
          if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); sort(); }
        });
        headers.appendChild(header);
      });
      headers.appendChild(h('th', { scope: 'col' }, '播放'));
      var table = h('table', { class: 'db-table music-search-table' }, h('thead', null, headers), body);
      var footer = h('div', { class: 'toolbar music-search-actions' });
      window.installMusicSearchColumns(table, footer, h);
      footer.appendChild(exportControl.button);
      var detailPanel = isEntityMode() && detailResult
        ? window.renderMusicResolvedEntity(h, detailResult, selectEntity) : null;
      resultHost.replaceChildren(
        detailPanel,
        h('div', { class: 'toolbar', style: 'margin:8px 0' },
          allBtn, noneBtn,
          h('span', { class: 'muted small' }, rows.length + ' 条结果')),
        h('div', { class: 'table-wrap' }, table), footer, exportControl.notice);
      syncSelection();
    }

    searchBtn.addEventListener('click', function () {
      if (busy || playbackLoading) return;
      if (isEntityMode() && entityControl) {
        updateCompletePanels();
        entityControl.startFromContext();
        return;
      }
      if (!keyword.value.trim()) {
        toast(isSingle() ? '请输入歌曲链接或 ID' : '请输入歌曲关键词', 'warning');
        keyword.focus();
        return;
      }
      var single = isSingle();
      var label = queryLabel();
      invalidateResult();
      busy = true;
      syncSelection();
      searchBtn.textContent = label + '中…';
      var request = isResolveMode() ? {
        platform: platformSel.value, reference: keyword.value,
        entity: modeSel.value === 'single' ? 'song' : modeSel.value
       } : {
        platform: platformSel.value, keyword: keyword.value,
        limit: limitSel.value
       };
       if (isEntityMode() && selectedEntityId) request.entity_id = selectedEntityId;
       post(isResolveMode() ? '/api/tools/music/resolve' : '/api/tools/music/search', request).then(function (result) {
        watchJob(jobHost, result.job, function (job) {
          busy = false;
          searchBtn.textContent = label;
          var outcome = job.result || {};
          toast(outcome.summary || label + '完成',
            outcome.failures && outcome.failures.length ? 'warning' : 'success');
          rows = (outcome.items || []).map(function (row) {
            return Object.assign({}, row, { row: row, checked: single || isEntityMode() });
          });
          detailResult = isResolveMode() ? outcome : null;
          searchOrder = { order: '', asc: true };
          exportControl.setResult(outcome);
          renderRows();
        }, {
          cancelable: true,
          onSettled: function (job) {
            busy = false;
            searchBtn.textContent = label;
            if (job.status === 'error') {
              toast(label + '失败：' + (job.error || '请检查输入后重试'), 'error');
            }
            syncSelection();
          },
          clearPollErrorOnSuccess: true,
          onPollError: function (_error, retry) { setTimeout(retry, 1000); }
        });
      }).catch(function (error) {
        busy = false;
        searchBtn.textContent = label;
        syncSelection();
        toast(label + '失败：' + error.message, 'error');
      });
    });

    function downloadSongs(picked) {
      if (busy || playbackLoading) return;
      busy = true;
      syncSelection();
      downloadBtn.disabled = true;
      downloadBtn.textContent = '下载中…';
      fallbackBox.disabled = coverBox.disabled = true;
      post('/api/tools/music/download', {
        items: picked, quality: qualitySel.value, fallback: fallbackBox.checked,
        include_cover: coverBox.checked
      }).then(function (result) {
        watchJob(jobHost, result.job, function (job) {
          var outcome = job.result || {};
          toast(outcome.summary || '下载完成',
            outcome.failures && outcome.failures.length ? 'warning' : 'success');
          var files = outcome.files || [];
          var list = h('div');
          if (files.length) {
            list.appendChild(h('div', { class: 'muted small',
              style: 'margin:6px 0' }, '下载目录：' + (outcome.out_dir || '')));
            files.forEach(function (file) {
              var name = (file.file || '').split(/[\\/]/).pop();
              list.appendChild(h('div', { class: 'muted small' },
              '已完成：' + name + (file.preview ? '（试听）' : '')
                + (file.quality ? ' · ' + file.quality : '')
                + (file.via ? ' · ' + file.via : '')));
            });
          }
          if ((outcome.failures || []).length) {
            list.appendChild(h('div', { class: 'muted small',
              style: 'margin-top:6px;color:var(--danger,#c62828)' },
              outcome.failures.map(function (fail) {
                return '失败：' + (fail.title || '') + '：' + fail.error;
              }).join('；')));
          }
          if (list.childNodes.length) {
            jobHost.appendChild(list);
          }
        }, {
          cancelable: true,
          onSettled: function (job) {
            busy = false;
            fallbackBox.disabled = coverBox.disabled = false;
            syncSelection();
            if (job.status === 'error') {
              toast('下载失败：' + (job.error || '未知错误'), 'error');
            }
          },
          clearPollErrorOnSuccess: true,
          onPollError: function (_error, retry) { setTimeout(retry, 1000); }
        });
      }).catch(function (error) {
        busy = false;
        fallbackBox.disabled = coverBox.disabled = false;
        syncSelection();
        toast('下载失败：' + error.message, 'error');
      });
    }
    downloadBtn.addEventListener('click', function () {
      if (busy || playbackLoading) return;
      var picked = rows.filter(function (row) { return row.checked; })
        .map(function (row) { return row.row; });
      if (!picked.length) {
        toast('请先勾选歌曲', 'warning');
        return;
      }
      downloadSongs(picked);
    });

    keyword.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') searchBtn.click();
    });
    var completeContext = {
      h: h, post: post, api: api, withToken: withToken, cycleSort: cycleSort, columnTools: columnTools,
      onSelectSong: selectSong,
      onDownloadPage: downloadSongs,
      onDownloadPlatform: function (platform) {
        if (entityDownloadPlatform === platform) return;
        entityDownloadPlatform = platform;
        refreshQualities();
      },
      onPlaySong: function (row) { playbackControl.play(row); },
      isBusy: function () { return busy || playbackLoading; },
      isCurrent: function () { return !!searchCard && searchCard.isConnected && state.route === 'music_download'; }
    };
    completeContext.jobPanel = function (namespace, onSummary, onChanged) {
      return window.MusicCompleteUI.jobPanel(completeContext, namespace, onSummary, onChanged);
    };
    completeControl = window.createMusicCompleteControl(completeContext);
    entityControl = window.createMusicEntityControl(completeContext);
    function updateCompletePanels() {
      if (!completeControl || !entityControl) return;
      completeControl.setVisible(modeSel.value === 'search' && platformSel.value === 'all');
      entityControl.setContext({ platform: platformSel.value, kind: modeSel.value,
        target: keyword.value, visible: isEntityMode() });
      resultHost.hidden = isEntityMode();
      downloadSettings.hidden = false;
    }
    renderRows();
    searchCard = h('div', { class: 'card music-search-card', style: 'margin-bottom:12px' },
      h('div', { class: 'row-title' }, '搜索并下载'),
      h('div', { class: 'toolbar music-search-inputs', style: 'margin-top:8px' },
        modeSel, platformSel, keyword, limitSel, completeControl.button, searchBtn),
      playbackHost, downloadSettings, completeControl.host, entityControl.host,
      resultHost, jobHost);
    updateCompletePanels();
    return searchCard;
  }

  function renderMusicRanking(root) {
    window.MusicRanking.mount(root, { h: h, post: post, api: api, watchJob: watchJob,
      current: function () { return state.route === 'music_ranking'; } });
  }

  function renderMusicDownload(root) {
    setLoading(root, '正在读取下载目录…');
    api('/api/music-download').then(function (data) {
      root.replaceChildren();
      var formats = (data.by_ext || []).map(function (item) {
        return item.ext + ' ' + fmtNumber(item.count);
      }).join(' · ');
      root.appendChild(buildMusicSearch());
      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' },
            '共 ' + fmtNumber(data.total) + ' 首 · ' + fmtBytes(data.bytes)),
          h('span', { style: 'flex:1' }),
          h('span', { class: 'muted small', title: data.root },
            '下载目录：' + (data.root || '-'))),
        h('div', { class: 'muted small', style: 'margin-top:6px' },
          (formats ? formats + ' · ' : '')
          + (data.truncated ? '（超过 3000 个，已截断）' : '已下载文件如下'))));
      var files = data.files || [];
      if (!files.length) {
        root.appendChild(empty(
          '下载目录内暂无音频文件。桌面端「下载」页搜索并下载后会出现在这里。'));
        return;
      }
      var body = h('tbody');
      files.forEach(function (row) {
        body.appendChild(h('tr', null,
          h('td', { class: 'ellipsis', title: row.rel }, row.name),
          h('td', null, h('span', { class: 'badge' }, row.ext)),
          h('td', { class: 'num' }, fmtBytes(row.size)),
          h('td', null, row.mtime)));
      });
      root.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '本地音乐文件'),
        h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, h('tr', null,
            h('th', null, '文件名'), h('th', null, '格式'),
            h('th', { class: 'num' }, '大小'), h('th', null, '时间'))), body))));
    }).catch(function (error) {
      setError(root, error, function () { renderMusicDownload(root); });
    });
  }

function renderMusicTag(root) {
    var generation = ++musicTagRenderGeneration;
    setLoading(root, '正在读取音乐目录与标签…');
    api('/api/music-tag?limit=120').then(function (data) {
      if (!root.isConnected || state.route !== 'music_tag' || generation !== musicTagRenderGeneration) return;
      root.replaceChildren();
      var files = (data.files || []).slice();
      var selected = '';
      var editorVersion = 0;
      var canLeaveEditor = function () { return true; };
      var closeWorkflow = function () {};
      var draftRoot = typeof data.root === 'string' ? data.root : '';
      var draftPrefix = JSON.stringify([draftRoot]).slice(0, -1) + ',';
      var checkedFiles = Object.create(null);
      var fileSort = { order: '', asc: true };
      var fileWidths = [];
      var compactFiles = root.clientWidth < 680;
      var fileViewKey = compactFiles ? 'title' : '';
      var automaticFileView = true;
      var fileColumns = [{ key: 'name', label: '文件名' }, { key: 'title', label: '标题' },
        { key: 'artist', label: '艺术家' }, { key: 'album', label: '专辑' },
        { key: 'year', label: '发行日期' }, { key: 'genre', label: '流派' }];
      function tagFieldLabel(field) {
        return field.name === 'year' ? Object.assign({}, field, { label: '发行日期' }) : field;
      }
      var fileChecks = [];
      var allCheck = null;
      var draftEditorBusy = false;
      var editorUnavailable = function () { return false; };
      var invalidateDraftPreview = function () {};
      var syncDraftPanel = function () {};
      var selectionStatus = h('span', { class: 'muted small', role: 'status', 'aria-live': 'polite' });
      var clearDraftBtn = h('button', { class: 'btn', type: 'button' }, '清空文字草稿');
      var editorHost = h('div');
      var jobHost = h('div');
      var tableHost = h('div', { 'data-music-tag-drafts': '1' });
      var matchHost = h('div');
      var matchPanel = null;
      var matchBusy = false;
      var renameHost = h('div');
      var renamePanel = null;
      var renameBusy = false;
      var unlockHost = h('div');
      var unlockPanel = false;
      var unlockBusy = false;
      var scanBusy = false;
      var matchButton = h('button', { class: 'btn', type: 'button' }, '自动匹配');
      var renameButton = h('button', { class: 'btn', type: 'button' }, '按标签批量改名');
      var unlockButton = h('button', { class: 'btn', type: 'button' }, '音乐解密');

      function draftKey(rel) { return JSON.stringify([draftRoot, rel]); }
      function currentDraftKeys() {
        return Object.keys(musicTagDrafts).filter(function (key) { return key.indexOf(draftPrefix) === 0; });
      }
      function selectedRows() { return files.filter(function (row) { return checkedFiles[row.rel]; }); }
      function draftUnavailable() {
        return scanBusy || matchBusy || renameBusy || unlockBusy || draftEditorBusy || editorUnavailable();
      }
      function syncSelectionControls() {
        var count = selectedRows().length;
        var unavailable = draftUnavailable();
        selectionStatus.textContent = '已选 ' + count + ' 个文件 · 当前目录文字草稿 ' + currentDraftKeys().length + ' 个';
        clearDraftBtn.disabled = unavailable || !currentDraftKeys().length;
        if (allCheck) {
          allCheck.checked = !!files.length && count === files.length;
          allCheck.indeterminate = count > 0 && count < files.length;
          allCheck.disabled = unavailable;
        }
        fileChecks.forEach(function (entry) { entry.disabled = unavailable; });
        syncDraftPanel();
      }
      tableHost.addEventListener('music-tag-drafts-changed', function () {
        if (!root.isConnected || state.route !== 'music_tag' || generation !== musicTagRenderGeneration) return;
        invalidateDraftPreview();
        renderFiles();
      });
      clearDraftBtn.addEventListener('click', function () {
        if (draftUnavailable()) return;
        var keys = currentDraftKeys();
        if (!keys.length || !window.confirm('清空当前音乐目录的 ' + keys.length
            + ' 个文件的文字草稿？\n\n仅移除浏览器内暂存记录，当前编辑表单内容保留；未写入的内容不会保存到文件。')) return;
        keys.forEach(function (key) { delete musicTagDrafts[key]; });
        musicTagDraftRevision++;
        musicTagDraftNotify();
      });
      function syncBatchButtons() {
        addFileBtn.disabled = addFolderBtn.disabled = matchButton.disabled = renameButton.disabled = unlockButton.disabled
          = scanBusy || matchBusy || renameBusy || unlockBusy;
        syncSelectionControls();
      }
      function prepareBatch() {
        if (scanBusy || matchBusy || renameBusy || unlockBusy) { toast('当前任务尚未结束，请稍后重试', 'info'); return false; }
        if (currentDraftKeys().length) {
          toast('请先逐个写入或清空当前音乐目录的文字草稿，再启动批量任务', 'info');
          return false;
        }
        if (!canLeaveEditor()) return false;
        closeWorkflow();
        invalidateDraftPreview();
        invalidateDraftPreview = syncDraftPanel = function () {};
        editorUnavailable = function () { return false; };
        draftEditorBusy = false;
        ++editorVersion;
        editorHost.replaceChildren();
        selected = '';
        canLeaveEditor = function () { return true; };
        renderFiles();
        return true;
      }
      matchButton.addEventListener('click', function () {
        if (matchBusy || renameBusy || scanBusy || unlockBusy) return;
        unlockHost.replaceChildren(); unlockPanel = false;
        renameHost.replaceChildren(); renamePanel = null;
        if (!matchPanel) matchPanel = window.createMusicMatchPanel(matchHost, {
          h: h, api: api, post: post, watchJob: watchJob, toast: toast,
          cycleSort: cycleSort, sortRows: sortRows,
          getFiles: function () { return files; }, canStart: prepareBatch,
          onBusy: function (value) {
            matchBusy = value;
            syncBatchButtons();
          },
          onSaved: function (result) {
            (result.rows || []).forEach(function (row) {
              if (row.fields) mergeFiles([Object.assign({ rel: row.rel }, row.fields)]);
            });
            renderFiles();
          }
        });
        matchHost.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      });
      renameButton.addEventListener('click', function () {
        if (matchBusy || renameBusy || scanBusy || unlockBusy) return;
        unlockHost.replaceChildren(); unlockPanel = false;
        matchHost.replaceChildren(); matchPanel = null;
        if (!renamePanel) renamePanel = window.createMusicRenamePanel(renameHost, {
          h: h, api: api, post: post, watchJob: watchJob, toast: toast,
          cycleSort: cycleSort, sortRows: sortRows,
          getFiles: function () { return files; }, canStart: prepareBatch,
          onBusy: function (value) { renameBusy = value; syncBatchButtons(); },
          onRenamed: function (result) {
            (result.rows || []).forEach(function (row) {
              if (row.moved !== true && row.status !== 'done') return;
              var file = files.find(function (item) { return item.rel === row.rel; });
              if (file && row.target_rel) {
                file.rel = row.target_rel;
                file.name = row.target_rel.split('/').pop();
              }
            });
            ++editorVersion; selected = ''; editorHost.replaceChildren();
            canLeaveEditor = function () { return true; };
            if (matchPanel) matchPanel.refreshFiles();
            renderFiles();
          }
        });
        renameHost.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      });
      unlockButton.addEventListener('click', function () {
        if (matchBusy || renameBusy || scanBusy || unlockBusy) return;
        matchHost.replaceChildren(); matchPanel = null;
        renameHost.replaceChildren(); renamePanel = null;
        if (!unlockPanel) {
          window.MaintenanceActions.mountUnlock(unlockHost, {
            h: h, api: api, post: post, watchJob: watchJob, fmtBytes: fmtBytes,
            cycleSort: cycleSort, sortRows: sortRows, columnTools: columnTools
          }, { canStart: prepareBatch, onBusy: function (value) { unlockBusy = value; syncBatchButtons(); } });
          unlockPanel = true;
        }
        unlockHost.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      });

      var relInput = h('input', {
        class: 'input', type: 'text', placeholder: '相对音乐目录的路径，留空 = 目录本身',
        style: 'flex:1;min-width:160px'
      });
      var addFileBtn = h('button', { class: 'btn', type: 'button' }, '添加文件');
      var addFolderBtn = h('button', { class: 'btn', type: 'button' }, '添加文件夹');

      function mergeFiles(rows) {
        invalidateDraftPreview();
        rows.forEach(function (row) {
          var index = files.findIndex(function (item) { return item.rel === row.rel; });
          if (index >= 0) files[index] = Object.assign({}, files[index], row);
          else files.unshift(row);
        });
      }

      function scan(folder) {
        if (scanBusy || matchBusy || renameBusy || unlockBusy) return;
        scanBusy = true;
        syncBatchButtons();
        post('/api/tools/music-tag/scan', { path: relInput.value, folder: folder })
          .then(function (result) {
            mergeFiles(result.files || []);
            if (matchPanel) matchPanel.refreshFiles();
            if (renamePanel) renamePanel.refreshFiles();
            renderFiles();
            toast('已加入 ' + (result.files || []).length + ' 个文件', 'success');
          }).catch(function (error) {
            toast('扫描失败：' + error.message, 'error');
          }).then(function () {
            scanBusy = false;
            syncBatchButtons();
          });
      }
      addFileBtn.addEventListener('click', function () { scan(false); });
      addFolderBtn.addEventListener('click', function () { scan(true); });

      function renderFiles(focusKey) {
        tableHost.replaceChildren();
        fileChecks = [];
        allCheck = null;
        if (!files.length) {
          tableHost.appendChild(empty('音乐目录内暂无音频文件。'));
          syncSelectionControls();
          return;
        }
        var columns = fileColumns.filter(function (column) {
          return !fileViewKey || column.key === 'name' || column.key === fileViewKey;
        });
        var viewSelect = h('select', { class: 'select', 'aria-label': '显示文件字段' },
          h('option', { value: '', selected: !fileViewKey }, '全部字段（宽表）'));
        fileColumns.slice(1).forEach(function (column) {
          viewSelect.appendChild(h('option', { value: column.key, selected: fileViewKey === column.key }, column.label));
        });
        viewSelect.addEventListener('change', function () {
          fileViewKey = viewSelect.value;
          automaticFileView = false;
          fileWidths = [];
          fileSort = { order: '', asc: true };
          renderFiles();
          tableHost.querySelector('select').focus();
        });
        var body = h('tbody');
        var records = files.map(function (row) {
          return Object.assign({}, row, { source: row, year: String(row.year || '') });
        });
        sortRows(records, columns, fileSort).forEach(function (record) {
          var row = record.source;
          var tr = h('tr', {
            style: 'cursor:pointer',
            class: row.rel === selected ? 'selected' : ''
          });
          var check = h('input', { type: 'checkbox', checked: !!checkedFiles[row.rel],
            'aria-label': '选择文件：' + row.name });
          fileChecks.push(check);
          check.addEventListener('click', function (event) { event.stopPropagation(); });
          check.addEventListener('change', function (event) {
            event.stopPropagation();
            if (draftUnavailable()) { check.checked = !!checkedFiles[row.rel]; return; }
            if (check.checked) checkedFiles[row.rel] = true; else delete checkedFiles[row.rel];
            invalidateDraftPreview();
            syncSelectionControls();
          });
          tr.appendChild(h('td', null, check));
          columns.forEach(function (column) {
            var value = row[column.key];
            var cell = h('td', { class: 'ellipsis', title: column.key === 'name' ? row.rel : String(value == null ? '' : value) });
            if (column.key === 'name') {
              cell.appendChild(h('span', { style: 'display:flex;align-items:center;gap:6px;min-width:0' },
                h('span', { class: 'ellipsis', style: 'min-width:0;flex:1' }, row.name),
                musicTagDrafts[draftKey(row.rel)] ? h('span', { class: 'badge', style: 'flex:none' }, '文字草稿') : null));
            } else cell.textContent = value == null || value === '' ? '-' : String(value);
            tr.appendChild(cell);
          });
          tr.addEventListener('click', function () {
            if (scanBusy || matchBusy || renameBusy || unlockBusy) { toast('批量任务尚未结束，请稍后编辑标签', 'info'); return; }
            if (selected === row.rel || !canLeaveEditor()) return;
            selected = row.rel;
            renderFiles();
            openEditor(row);
          });
          body.appendChild(tr);
        });
        allCheck = h('input', { type: 'checkbox', 'aria-label': '全选当前文件列表' });
        allCheck.addEventListener('change', function () {
          if (draftUnavailable()) { syncSelectionControls(); return; }
          var checked = allCheck.checked;
          files.forEach(function (row) { if (checked) checkedFiles[row.rel] = true; else delete checkedFiles[row.rel]; });
          fileChecks.forEach(function (check) { check.checked = checked; });
          invalidateDraftPreview();
          syncSelectionControls();
        });
        var head = h('tr', null, h('th', { style: 'width:36px' }, allCheck));
        var focusButton = null;
        columns.forEach(function (column) {
          var active = fileSort.order === column.key;
          var button = h('button', { class: 'btn ghost mini', type: 'button', title: column.label,
            style: 'max-width:100%;padding:3px 0;overflow:hidden;text-overflow:ellipsis;vertical-align:top',
            onclick: function () { cycleSort(fileSort, column.key); renderFiles(column.key); }
          }, column.label + (active ? (fileSort.asc ? ' ↑' : ' ↓') : ''));
          if (focusKey === column.key) focusButton = button;
          head.appendChild(h('th', { 'aria-sort': active ? (fileSort.asc ? 'ascending' : 'descending') : 'none' }, button));
        });
        var table = h('table', { class: 'db-table music-file-table', 'aria-label': '已载入音乐文件',
          style: 'min-width:0;table-layout:fixed' }, h('thead', null, head), body);
        var footer = h('div', { class: 'toolbar', style: 'margin-top:8px' },
          h('span', { class: 'muted small' }, '已载入 ' + files.length + ' 个文件；排序仅作用于此列表。'), h('span', { class: 'spacer' }));
        tableHost.appendChild(h('div', { class: 'toolbar', style: 'margin-bottom:8px' },
          h('label', { class: 'check' }, '显示字段', viewSelect)));
        tableHost.appendChild(h('div', { class: 'table-wrap' }, table));
        tableHost.appendChild(footer);
        columnTools(table, footer, [{ key: 'row_no', label: '' }].concat(columns), records, fileWidths,
          { allowHorizontalScroll: !fileViewKey && compactFiles });
        syncSelectionControls();
        if (focusButton) focusButton.focus();
      }

      function openEditor(row) {
        closeWorkflow();
        invalidateDraftPreview();
        invalidateDraftPreview = syncDraftPanel = function () {};
        editorUnavailable = function () { return false; };
        draftEditorBusy = false;
        var version = ++editorVersion;
        function activeEditor() {
          return root.isConnected && state.route === 'music_tag' && generation === musicTagRenderGeneration
            && version === editorVersion && selected === row.rel;
        }
        setLoading(editorHost, '正在读取标签…');
        api('/api/music-tag/detail?rel=' + encodeURIComponent(row.rel))
          .then(function (detail) {
            if (!activeEditor()) return;
            var fields = detail.fields || {};
            var formFields = Object.assign({}, fields, musicTagDrafts[draftKey(row.rel)] || {});
            var fieldSchema = (detail.field_schema || []).map(tagFieldLabel);
            var inputs = {};
            var grid = h('div', { class: 'form-grid' });
            fieldSchema.filter(function (field) {
              return field.name !== 'lyrics';
            }).forEach(function (field) {
              var key = field.name;
              var input = h('input', {
                class: 'input', type: 'text', value: formFields[key] || ''
              });
              if (key === 'year') input.placeholder = 'YYYY、YYYY-MM 或 YYYY-MM-DD';
              inputs[key] = input;
              grid.appendChild(h('label', null,
                h('span', { class: 'muted small' }, field.label || key), input));
            });
            var lyrics = h('textarea', {
              class: 'textarea', rows: '8',
              placeholder: '歌词（LRC 或纯文本）'
            });
            lyrics.value = formFields.lyrics || '';
            var lyricHost = h('div');
            var historyHost = h('div');
            var encodingHost = h('div');
            var pictureHost = h('div');
            var textHost = h('div');
            var draftHost = h('div');
            var textControls = [];
            var syncTextControls = function () {};
            var invalidateTextPreview = function () {};
            var syncCandidateControls = function () {};
            var invalidateCandidatePreview = function () {};
            function invalidateText() {
              invalidateTextPreview(); invalidateDraftPreview(); invalidateCandidatePreview();
            }
            grid.addEventListener('input', function () { invalidateText(); });
            lyrics.addEventListener('input', function () { invalidateText(); });
            var pictureEditor = null;
            var saveBtn = h('button', { class: 'btn primary', type: 'button' },
              '写入标签');
            var lyricBtn = h('button', { class: 'btn', type: 'button' },
              '抓取歌词');
            var historyBtn = h('button', { class: 'btn', type: 'button' },
              '标签历史');
            var coverBtn = h('button', { class: 'btn', type: 'button' },
              '提取封面');
            var encodingBtn = h('button', { class: 'btn', type: 'button' },
              '编码修复');
            var pictureBtn = h('button', { class: 'btn', type: 'button' }, '编辑图片');
            var textBtn = h('button', { class: 'btn', type: 'button' }, '查找替换');
            var draftBtn = h('button', { class: 'btn', type: 'button' }, '套用文字草稿');
            var busy = false;
            var persistedFields = Object.assign({}, fields);

            function currentFormChanged() {
              return Object.keys(inputs).some(function (key) {
                return inputs[key].value !== String(persistedFields[key] || '');
              }) || lyrics.value !== String(persistedFields.lyrics || '');
            }
            function unstagedFormChanged() {
              var patch = musicTagDrafts[draftKey(row.rel)] || {};
              var lyricBaseline = Object.prototype.hasOwnProperty.call(patch, 'lyrics') ? patch.lyrics : persistedFields.lyrics;
              return Object.keys(inputs).some(function (key) {
                var baseline = Object.prototype.hasOwnProperty.call(patch, key) ? patch[key] : persistedFields[key];
                return inputs[key].value !== String(baseline || '');
              }) || lyrics.value !== String(lyricBaseline || '');
            }
            function workflowBusy() {
              return !!(workflow && workflow.isRunning()) || !!(window.musicTagSettingsState && window.musicTagSettingsState());
            }
            editorUnavailable = function () { return busy || workflowBusy() || !!(pictureEditor && pictureEditor.isReading()); };
            canLeaveEditor = function () {
              if (busy || workflowBusy() || (pictureEditor && pictureEditor.isReading())) {
                toast('当前任务尚未结束，请稍后切换音乐文件', 'info');
                return false;
              }
              if ((unstagedFormChanged() || (pictureEditor && pictureEditor.isDirty()))
                && !window.confirm('切换音乐文件将放弃当前未保存的修改。继续？')) return false;
              return !workflow || workflow.close();
            };
            function updatePictureBusy() {
              var locked = busy || workflowBusy();
              if (pictureEditor) pictureEditor.setBusy(locked);
              [saveBtn, lyricBtn, coverBtn, historyBtn, encodingBtn, pictureBtn, textBtn, draftBtn, xlsxBtn, manualBtn, settingsBtn].forEach(function (button) {
                button.disabled = locked;
              });
              settingsBtn.disabled = busy || !!(window.musicTagSettingsState && window.musicTagSettingsState() === 'saving') || !!(workflow && workflow.isRunning() && !(window.musicTagSettingsState && window.musicTagSettingsState()));
              syncTextControls();
              syncCandidateControls();
              if (activeEditor()) { draftEditorBusy = locked; syncSelectionControls(); }
              Object.keys(inputs).forEach(function (key) { inputs[key].disabled = locked; });
              lyrics.disabled = locked;
            }
            draftBtn.addEventListener('click', function () {
              if (draftUnavailable()) return;
              if (draftHost.childNodes.length) {
                draftHost.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                return;
              }
              var fieldChecks = [];
              var fieldBox = h('div');
              function controlFor(key) { return key === 'lyrics' ? lyrics : inputs[key]; }
              [
                { label: '基础信息', keys: ['title', 'artist', 'album', 'albumartist', 'year', 'genre'] },
                { label: '补充信息', keys: ['track', 'track_count', 'disc', 'disc_count', 'composer', 'lyricist', 'comment'] },
                { label: '歌词', keys: ['lyrics'] }
              ].forEach(function (group) {
                var choices = h('div', { class: 'toolbar' });
                fieldSchema.filter(function (field) {
                  return field.type === 'str' && group.keys.indexOf(field.name) >= 0 && controlFor(field.name);
                }).forEach(function (field) {
                  var check = h('input', { type: 'checkbox', checked: ['artist', 'album'].indexOf(field.name) >= 0,
                    'aria-label': '草稿字段：' + (field.label || field.name) });
                  fieldChecks.push({ key: field.name, label: field.label || field.name, check: check });
                  choices.appendChild(h('label', { class: 'check' }, check, field.label || field.name));
                });
                if (choices.childNodes.length) {
                  fieldBox.appendChild(h('fieldset', { style: 'min-width:0;border:0;padding:0;margin:8px 0' },
                    h('legend', { class: 'muted small', style: 'margin-bottom:4px' }, group.label), choices));
                }
              });
              var allFieldsBtn = h('button', { class: 'btn mini', type: 'button' }, '全选字段');
              var clearFieldsBtn = h('button', { class: 'btn mini', type: 'button',
                title: '取消全部草稿字段选择，不改表单文字' }, '清空字段');
              var status = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite' },
                '勾选文件和字段后预览；空值也会暂存，写入时会清除该字段。');
              var preview = h('textarea', { class: 'textarea', rows: '8', readonly: true,
                'aria-label': '文字草稿预览', style: 'margin-top:8px' });
              var previewBtn = h('button', { class: 'btn', type: 'button' }, '预览草稿');
              var stageBtn = h('button', { class: 'btn primary', type: 'button', disabled: true }, '暂存到所选文件');
              var closeBtn = h('button', { class: 'btn', type: 'button' }, '关闭草稿面板');
              var snapshot = null;
              function signature() {
                return JSON.stringify([musicTagDraftRevision, selectedRows().map(function (file) { return file.rel; }),
                  fieldChecks.map(function (entry) { return [entry.key, entry.check.checked, controlFor(entry.key).value]; })]);
              }
              function invalidate() {
                snapshot = null;
                stageBtn.disabled = true;
                preview.value = '';
                status.textContent = '内容或选择已变化，请重新预览草稿。';
              }
              previewBtn.addEventListener('click', function () {
                if (draftUnavailable() || !activeEditor()) return;
                invalidate();
                var targets = selectedRows();
                var chosen = fieldChecks.filter(function (entry) { return entry.check.checked; });
                if (!draftRoot) { status.textContent = '当前音乐目录尚未就绪，无法绑定文字草稿。'; return; }
                if (!targets.length || !chosen.length) { status.textContent = '请勾选文件，并至少选择一个草稿字段。'; return; }
                if (targets.length > 100) { status.textContent = '每次最多暂存 100 个文件，请缩小选择范围。'; return; }
                var sourceSize = 0;
                chosen.forEach(function (entry) { sourceSize += controlFor(entry.key).value.length; });
                if (sourceSize > 1000000) { status.textContent = '所选字段超过 1,000,000 个字符，请缩小范围。'; return; }
                var pending = Object.create(null);
                targets.forEach(function (file) {
                  var key = draftKey(file.rel);
                  var patch = Object.assign({}, musicTagDrafts[key] || {});
                  chosen.forEach(function (entry) { patch[entry.key] = controlFor(entry.key).value; });
                  pending[key] = patch;
                });
                var keys = Object.keys(musicTagDrafts).concat(Object.keys(pending).filter(function (key) {
                  return !Object.prototype.hasOwnProperty.call(musicTagDrafts, key);
                }));
                var size = 0;
                for (var i = 0; i < keys.length && size <= 1000000; i++) {
                  var key = keys[i], patch = pending[key] || musicTagDrafts[key];
                  size += key.length;
                  Object.keys(patch).forEach(function (name) { size += name.length + patch[name].length; });
                }
                if (size > 1000000) {
                  status.textContent = '累计文字草稿超过 1,000,000 个字符（含路径和字段键），请先写入或清空部分草稿。';
                  return;
                }
                function excerpt(value) {
                  value = String(value == null ? '' : value);
                  return value ? (value.length > 200 ? value.slice(0, 200) + '…（预览省略）' : value) : '（空值）';
                }
                preview.value = targets.map(function (file) {
                  var previous = musicTagDrafts[draftKey(file.rel)] || {};
                  return excerpt(file.rel) + '\n' + chosen.map(function (entry) {
                    var known = Object.prototype.hasOwnProperty.call(previous, entry.key);
                    var old = previous[entry.key];
                    if (!known && file.rel === row.rel && Object.prototype.hasOwnProperty.call(persistedFields, entry.key)) {
                      old = persistedFields[entry.key];
                      known = true;
                    }
                    if (!known && Object.prototype.hasOwnProperty.call(file, entry.key)) {
                      old = file[entry.key];
                      known = true;
                    }
                    return entry.label + '：' + (known ? excerpt(old) : '（未读取，逐个打开核对）')
                      + ' → ' + excerpt(controlFor(entry.key).value);
                  }).join('\n');
                }).join('\n\n');
                snapshot = { signature: signature(), pending: pending };
                status.textContent = '将暂存 ' + targets.length + ' 个文件的 ' + chosen.length
                  + ' 个字段；原值来自已有草稿、当前详情或列表快照，未提供的原值标为未读取。逐个打开核对后仍需手动写入。';
                syncDraftPanel();
              });
              stageBtn.addEventListener('click', function () {
                if (draftUnavailable() || !activeEditor() || !snapshot) return;
                if (snapshot.signature !== signature()) { invalidate(); return; }
                var pending = snapshot.pending;
                Object.keys(pending).forEach(function (key) { musicTagDrafts[key] = pending[key]; });
                musicTagDraftRevision++;
                musicTagDraftNotify();
                status.textContent = '已暂存到 ' + Object.keys(pending).length + ' 个文件，仅保留在本浏览器标签页内存中；请逐个打开核对并写入标签。';
              });
              closeBtn.addEventListener('click', function () {
                draftHost.replaceChildren();
                invalidateDraftPreview = syncDraftPanel = function () {};
                draftBtn.focus();
              });
              function chooseFields(checked) {
                if (draftUnavailable() || !activeEditor()) return;
                fieldChecks.forEach(function (entry) { entry.check.checked = checked; });
                invalidate();
              }
              allFieldsBtn.addEventListener('click', function () { chooseFields(true); });
              clearFieldsBtn.addEventListener('click', function () { chooseFields(false); });
              fieldChecks.forEach(function (entry) { entry.check.addEventListener('change', invalidate); });
              invalidateDraftPreview = invalidate;
              syncDraftPanel = function () {
                var unavailable = draftUnavailable();
                [previewBtn, closeBtn, allFieldsBtn, clearFieldsBtn].concat(fieldChecks.map(function (entry) { return entry.check; }))
                  .forEach(function (control) { control.disabled = unavailable; });
                stageBtn.disabled = unavailable || !snapshot;
              };
              draftHost.replaceChildren(h('div', { class: 'card', style: 'margin-top:8px' },
                h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '文字草稿 · 所选文件'),
                h('div', { class: 'muted small' },
                  '从当前表单套用所选文字（含歌词，不含图片）；每批最多 100 文件，累计最多 1,000,000 字符。内部切页保留，刷新或关闭会丢失。全选 / 清空仅改变字段勾选。'),
                h('div', { class: 'toolbar', style: 'margin-top:8px' }, allFieldsBtn, clearFieldsBtn),
                fieldBox, preview, status,
                h('div', { class: 'toolbar', style: 'margin-top:8px' }, closeBtn, previewBtn, stageBtn)));
              syncDraftPanel();
              draftHost.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            });
            var workflowHost = h('div');
            var workflow = null;
            closeWorkflow = function () { if (workflow) workflow.close(); };
            function currentValues() {
              var value = {};
              var allowed = ['title', 'artist', 'album', 'albumartist', 'year', 'track', 'track_count',
                'disc', 'disc_count', 'genre', 'composer', 'lyricist', 'comment'];
              allowed.forEach(function (key) { if (inputs[key]) value[key] = inputs[key].value; });
              value.lyrics = lyrics.value;
              return value;
            }
            function workflowSignature() {
              return JSON.stringify([version, row.rel, musicTagDraftRevision, currentValues(),
                selectedRows().map(function (file) { return file.rel; })]);
            }
            function ensurePictureEditor() {
              if (!pictureEditor) pictureEditor = window.createMusicPictureEditor(pictureHost, {
                h: h, api: api, withToken: withToken, fmtBytes: fmtBytes, toast: toast,
                rel: row.rel, isBusy: function () { return busy; }, isActive: activeEditor
              });
              return pictureEditor;
            }
            function stageCurrent(patch, picture, identity) {
              if (!activeEditor() || busy) throw new Error('当前编辑器不可用，请重新打开文件');
              if (picture) ensurePictureEditor().stageFront(picture, identity);
              Object.keys(patch).forEach(function (key) {
                if (key === 'lyrics') lyrics.value = patch[key];
                else if (inputs[key]) inputs[key].value = patch[key];
              });
              invalidateText();
            }
            function stageRows(entries) {
              if (!activeEditor() || busy) throw new Error('当前编辑器不可用，请重新打开文件');
              var pending = Object.assign({}, musicTagDrafts);
              entries.forEach(function (entry) {
                pending[draftKey(entry.rel)] = Object.assign({}, pending[draftKey(entry.rel)] || {}, entry.fields);
              });
              if (JSON.stringify(pending).length > 1000000) throw new Error('累计草稿超过上限，请先写入或清空部分草稿');
              entries.forEach(function (entry) {
                musicTagDrafts[draftKey(entry.rel)] = pending[draftKey(entry.rel)];
                if (entry.rel === row.rel) stageCurrent(entry.fields, null);
              });
              musicTagDraftRevision++; musicTagDraftNotify();
            }
            function openWorkflow(kind) {
              if (!activeEditor() || busy) return;
              if (!workflow) workflow = window.createMusicTagWorkflow(workflowHost, {
                h: h, api: api, post: post, watchJob: watchJob, cycleSort: cycleSort, sortRows: sortRows, columnTools: columnTools,
                filename: row.name, isActive: activeEditor, isBusy: function () { return busy; },
                onBusyChange: updatePictureBusy,
                signature: workflowSignature, getForm: currentValues, stageCurrent: stageCurrent, stageRows: stageRows,
                preparePictures: function () { return ensurePictureEditor().ready(); },
                getRows: function (isCurrent) {
                  var targets = selectedRows(); if (!targets.length) targets = [row];
                  if (targets.length > 100) return Promise.reject(new Error('每次最多选择 100 个文件'));
                  var result = [], chain = Promise.resolve();
                  targets.forEach(function (target, index) {
                    chain = chain.then(function () {
                      if (!activeEditor() || !isCurrent()) throw new Error('面板、文件或选择已变化，请重新预览');
                      return api('/api/music-tag/detail?rel=' + encodeURIComponent(target.rel));
                    }).then(function (data) {
                      if (!activeEditor() || !isCurrent()) throw new Error('面板、文件或选择已变化，请重新预览');
                      var fields = target.rel === row.rel ? currentValues()
                        : Object.assign({}, data.fields, musicTagDrafts[draftKey(target.rel)] || {});
                      var draft = {}; Object.keys(fields).forEach(function (key) {
                        if (Object.prototype.hasOwnProperty.call(currentValues(), key)) draft[key] = String(fields[key] == null ? '' : fields[key]);
                      });
                      result.push({ id: String(index), filename: target.name, fields: draft, rel: target.rel });
                    });
                  });
                  return chain.then(function () { return result; });
                }
              });
              workflow.open(kind); workflowHost.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            }
            var xlsxBtn = h('button', { class: 'btn', type: 'button', onclick: function () { openWorkflow('xlsx'); } }, 'XLSX 表格匹配');
            var manualBtn = h('button', { class: 'btn', type: 'button', onclick: function () { openWorkflow('manual'); } }, '手动网络匹配');
            var settingsBtn = h('button', { class: 'btn', type: 'button', onclick: function () { openWorkflow('settings'); } }, '音乐标签设置');
            textBtn.addEventListener('click', function () { openWorkflow('text'); });
            grid.addEventListener('input', function () { if (workflow) workflow.invalidate(); });
            lyrics.addEventListener('input', function () { if (workflow) workflow.invalidate(); });
            pictureBtn.addEventListener('click', function () {
              if (busy || workflowBusy()) return;
              ensurePictureEditor();
              pictureHost.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            });

            function showHistory(data) {
              var rows = data.rows || [];
              historyHost.replaceChildren();
              if (!rows.length) {
                historyHost.appendChild(empty('该文件还没有标签历史。写入标签后会自动记录快照。'));
                return;
              }
              var card = h('div', { class: 'card', style: 'margin-top:8px' });
              card.appendChild(h('div', { class: 'row-title', style: 'margin-bottom:8px' },
                '标签历史 · ' + rows.length + ' 条（最多保留 5 条）'));
              var preview = h('div', { class: 'card', style: 'margin-top:8px' });
              preview.appendChild(h('div', { class: 'muted small' }, '选择「预览」查看快照内容。'));
              var list = h('div', { style: 'display:grid;gap:8px' });
              var historyFields = (data.field_schema || fieldSchema).map(tagFieldLabel);
              function renderSnapshot(item) {
                preview.replaceChildren(h('div', { class: 'row-title', style: 'margin-bottom:8px' },
                  '快照内容 · ' + (item.time || '-')));
                historyFields.forEach(function (field) {
                  var key = field.name;
                  var value = String(item[key] || '');
                  var row = h('div', { class: 'kv' },
                    h('span', { class: 'muted' }, field.label || key),
                    h('span', { style: 'white-space:pre-wrap;overflow-wrap:anywhere' },
                      value || '-'));
                  preview.appendChild(row);
                });
              }
              rows.forEach(function (item) {
                var previewBtn = h('button', { class: 'btn mini', type: 'button' }, '预览');
                var loadBtn = h('button', { class: 'btn mini', type: 'button' }, '载入编辑器');
                previewBtn.addEventListener('click', function () {
                  renderSnapshot(item);
                });
                loadBtn.addEventListener('click', function () {
                  if (busy || workflowBusy()) return;
                  if (currentFormChanged() && !window.confirm(
                    '载入历史快照将替换当前未保存的修改。继续？')) return;
                  Object.keys(inputs).forEach(function (key) {
                    inputs[key].value = String(item[key] || '');
                  });
                  lyrics.value = String(item.lyrics || '');
                  invalidateText();
                  toast('已载入历史快照，请检查后手动写入', 'success');
                });
                list.appendChild(h('div', { class: 'toolbar', style: 'min-width:0' },
                  h('span', { class: 'ellipsis', title: item.time || '',
                    style: 'flex:1;min-width:0' },
                    [item.time, item.title, item.artist].filter(Boolean).join(' · ')),
                  previewBtn, loadBtn));
              });
              card.appendChild(list);
              card.appendChild(preview);
              historyHost.appendChild(card);
              renderSnapshot(rows[0]);
            }

            historyBtn.addEventListener('click', function () {
              if (busy || workflowBusy()) return;
              historyBtn.disabled = true;
              api('/api/music-tag/history?rel=' + encodeURIComponent(row.rel))
                .then(showHistory)
                .catch(function (error) {
                  setError(historyHost, error, function () { historyBtn.click(); });
                }).then(function () { historyBtn.disabled = false; });
            });

            encodingBtn.addEventListener('click', function () {
              if (busy || workflowBusy()) return;
              var fieldSelect = h('select', { class: 'select' });
              var encodingOptions = h('datalist', { id: 'music-tag-encoding-options' });
              var encodingSelect = h('input', {
                class: 'input', type: 'text', list: 'music-tag-encoding-options',
                placeholder: '输入或选择编码'
              });
              var previewText = h('textarea', {
                class: 'textarea', rows: '6', readonly: '',
                placeholder: '选择字段和编码后预览结果'
              });
              var previewBtn = h('button', { class: 'btn', type: 'button', disabled: true }, '预览');
              var loadBtn = h('button', { class: 'btn primary', type: 'button', disabled: '' },
                '载入编辑器');
              var panel = h('div', { class: 'card', style: 'margin-top:8px' },
                h('div', { class: 'toolbar' },
                  h('label', null, h('span', { class: 'muted small' }, '字段'), fieldSelect),
                  h('label', null, h('span', { class: 'muted small' }, '编码'), encodingSelect),
                  previewBtn, loadBtn), encodingOptions, previewText);
              encodingHost.replaceChildren(panel);
              lyricHost.replaceChildren();
              var previewSequence = 0;
              function previewEncoding() {
                if (busy || workflowBusy()) return;
                var sequence = ++previewSequence;
                previewBtn.disabled = true;
                loadBtn.disabled = true;
                previewText.value = '正在生成编码预览…';
                post('/api/music-tag/encoding-preview', {
                  rel: row.rel, field: fieldSelect.value,
                  encoding: encodingSelect.value,
                  current: inputs[fieldSelect.value].value
                }).then(function (result) {
                  if (sequence !== previewSequence) return;
                  previewText.value = '原值：' + (result.current || '')
                    + '\n\n预览：' + (result.preview || '');
                  loadBtn.disabled = !result.changed;
                  loadBtn.onclick = function () {
                    if (busy || workflowBusy()) return;
                    if (inputs[result.field].value !== result.current
                        && !window.confirm('当前字段已修改，载入预览将替换该字段。继续？')) return;
                    inputs[result.field].value = result.preview;
                    invalidateText();
                    toast('已载入编辑器，请检查后手动写入', 'success');
                  };
                }).catch(function (error) {
                  if (sequence !== previewSequence) return;
                  previewText.value = '编码预览失败：' + error.message;
                }).then(function () {
                  if (sequence === previewSequence) previewBtn.disabled = false;
                });
              }
              previewBtn.addEventListener('click', previewEncoding);
              fieldSelect.addEventListener('change', previewEncoding);
              encodingSelect.addEventListener('change', previewEncoding);
              api('/api/music-tag/encoding-profiles').then(function (data) {
                (data.fields || []).forEach(function (field) {
                  fieldSelect.appendChild(h('option', { value: field.name }, field.label));
                });
                (data.profiles || []).forEach(function (encoding) {
                  encodingOptions.appendChild(h('option', { value: encoding }));
                });
                if (!encodingOptions.options.length) {
                  throw new Error('没有可用的编码方式，请刷新页面重试');
                }
                encodingSelect.value = data.profiles[0];
                previewBtn.disabled = false;
                if (inputs[fieldSelect.value] && inputs[fieldSelect.value].value) {
                  previewEncoding();
                } else {
                  previewText.value = '所选字段为空，请更换字段或先填写标签。';
                }
              }).catch(function (error) {
                previewText.value = '编码预览失败：' + error.message;
              });
            });

            coverBtn.addEventListener('click', function () {
              if (busy || workflowBusy()) return;
              if (!window.confirm('提取「' + row.name + '」的内嵌封面？\n\n'
                  + '图片写入同一音乐目录；同名图片已存在时会跳过，不会覆盖。')) return;
              busy = true;
              updatePictureBusy();
              coverBtn.disabled = true;
              coverBtn.textContent = '提取中…';
              post('/api/tools/music-tag/cover/extract', {
                rel: row.rel, confirmed: true
              }).then(function (result) {
                watchJob(jobHost, result.job, function () {}, {
                  cancelable: true,
                  onSettled: function (job) {
                    busy = false;
                    updatePictureBusy();
                    coverBtn.disabled = false;
                    coverBtn.textContent = '提取封面';
                    if (job.status === 'error') {
                      toast('提取封面失败：' + (job.error || '请检查图片和目标目录'), 'error');
                    }
                  },
                  onPollError: function (_error, retry) {
                    setTimeout(retry, 1000);
                  }
                });
              }).catch(function (error) {
                busy = false;
                updatePictureBusy();
                coverBtn.disabled = false;
                coverBtn.textContent = '提取封面';
                toast('提取封面失败：' + error.message, 'error');
              });
            });

            saveBtn.addEventListener('click', function () {
              if (busy || workflowBusy()) return;
              var picturePayload;
              try { picturePayload = pictureEditor && pictureEditor.payload(); }
              catch (error) { toast(error.message, 'error'); return; }
              if (picturePayload && !window.confirm('将图片修改写入「' + row.name
                  + '」？\n\n保存后会替换文件中的内嵌图片列表，已移除的图片将不再保留。')) return;
              busy = true;
              updatePictureBusy();
              saveBtn.disabled = true;
              saveBtn.textContent = '写入中…';
              var payloadFields = {};
              Object.keys(inputs).forEach(function (key) {
                payloadFields[key] = inputs[key].value;
              });
              payloadFields.lyrics = lyrics.value;
              var submittedDraftKey = draftKey(row.rel);
              var submittedDraft = musicTagDrafts[submittedDraftKey];
              post('/api/tools/music-tag/write', Object.assign({
                rel: row.rel, fields: payloadFields, include_pictures: !!pictureEditor
              }, picturePayload || {}, picturePayload ? { confirmed: true } : {})).then(function (result) {
                watchJob(jobHost, result.job, function (job) {
                  var outcome = job.result || {};
                  toast(outcome.summary || '已写入', 'success');
                  var fresh = outcome.fields || {};
                  Object.keys(inputs).forEach(function (key) {
                    inputs[key].value = fresh[key] || '';
                  });
                  lyrics.value = fresh.lyrics || '';
                  persistedFields = Object.assign({}, fresh);
                  if (submittedDraft && musicTagDrafts[submittedDraftKey] === submittedDraft) {
                    delete musicTagDrafts[submittedDraftKey];
                    musicTagDraftRevision++;
                    musicTagDraftNotify();
                  }
                  invalidateText();
                  if (pictureEditor && outcome.picture_state) pictureEditor.commit(outcome.picture_state);
                  var target = files.find(function (item) { return item.rel === row.rel; });
                  if (target) {
                    target.title = fresh.title || '';
                    target.artist = fresh.artist || '';
                    target.album = fresh.album || '';
                    target.year = fresh.year || '';
                    target.genre = fresh.genre || '';
                    renderFiles();
                  }
                }, {
                  onSettled: function (job) {
                    busy = false;
                    updatePictureBusy();
                    saveBtn.disabled = false;
                    saveBtn.textContent = '写入标签';
                    if (job.status === 'error') {
                      toast('写入失败：' + (job.error || '未知错误'), 'error');
                    }
                  },
                  onPollError: function (_error, retry) {
                    setTimeout(retry, 1000);
                  }
                });
              }).catch(function (error) {
                busy = false;
                updatePictureBusy();
                saveBtn.disabled = false;
                saveBtn.textContent = '写入标签';
                toast('写入失败：' + error.message, 'error');
              });
            });

            function showCandidateText(available, host, originButton) {
              function unavailable() { return !activeEditor() || editorUnavailable() || !host.isConnected; }
              if (unavailable()) return;
              invalidateCandidatePreview();
              var checks = available.map(function (field) {
                return { key: field.key, label: field.label, next: field.next,
                  check: h('input', { type: 'checkbox', checked: field.next !== '' }) };
              });
              var scope = h('div', { class: 'toolbar' });
              checks.forEach(function (entry) {
                scope.appendChild(h('label', { class: 'check' }, entry.check, entry.label));
              });
              var preview = h('textarea', { class: 'textarea', rows: '6', readonly: true,
                'aria-label': '候选标签预览', style: 'margin-top:8px' });
              var status = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite' },
                '空值默认不选；勾选空值将清空对应字段。载入后仍需手动写入标签。');
              var previewBtn = h('button', { class: 'btn', type: 'button' }, '预览回填');
              var loadBtn = h('button', { class: 'btn primary', type: 'button', disabled: true }, '载入表单');
              var closeBtn = h('button', { class: 'btn', type: 'button' }, '关闭回填');
              var snapshot = null;
              var panel = h('div', { class: 'card', style: 'margin-top:8px;min-width:0' },
                h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '候选文字 · 当前文件'),
                scope, preview, status,
                h('div', { class: 'toolbar', style: 'margin-top:8px' }, closeBtn, previewBtn, loadBtn));
              function signature() { return checks.map(function (entry) { return entry.check.checked; }).join(','); }
              function invalidate() {
                snapshot = null; loadBtn.disabled = true; preview.value = '';
                status.textContent = '内容已变化，请重新预览回填。';
              }
              function excerpt(value) {
                return value === '' ? '空值' : (value.length > 2000 ? value.slice(0, 2000) + '…（预览省略）' : value);
              }
              previewBtn.addEventListener('click', function () {
                if (unavailable() || !panel.isConnected) return;
                invalidate();
                var chosen = checks.filter(function (entry) { return entry.check.checked; });
                if (!chosen.length) { status.textContent = '请至少选择一个回填字段。'; return; }
                var sourceSize = 0, outputSize = 0, changes = [];
                chosen.forEach(function (entry) {
                  var old = inputs[entry.key].value;
                  sourceSize += old.length; outputSize += entry.next.length;
                  if (old !== entry.next) changes.push({ key: entry.key, label: entry.label, old: old, next: entry.next });
                });
                if (sourceSize > 1000000 || outputSize > 1000000) {
                  status.textContent = '所选字段的原文或候选文字合计超过 1,000,000 个字符，请缩小范围。'; return;
                }
                preview.value = changes.map(function (entry) {
                  return entry.label + '\n原值：' + excerpt(entry.old) + '\n候选：'
                    + (entry.next === '' ? '空值（将清空）' : excerpt(entry.next));
                }).join('\n\n');
                status.textContent = changes.length ? ('将回填 ' + changes.length
                  + ' 个字段；仅修改当前表单，尚未写入文件。') : '没有需要回填的文字。';
                snapshot = changes.length ? { signature: signature(), changes: changes, lyrics: lyrics.value,
                  values: Object.keys(inputs).map(function (key) { return { key: key, value: inputs[key].value }; }) } : null;
                loadBtn.disabled = !snapshot;
              });
              loadBtn.addEventListener('click', function () {
                if (unavailable() || !panel.isConnected || !snapshot) return;
                if (snapshot.signature !== signature() || snapshot.lyrics !== lyrics.value
                    || snapshot.values.some(function (entry) { return inputs[entry.key].value !== entry.value; })) {
                  invalidate(); return;
                }
                snapshot.changes.forEach(function (entry) { inputs[entry.key].value = entry.next; });
                invalidateText();
                status.textContent = '已载入当前表单，尚未写入文件；请检查后手动写入标签。';
              });
              closeBtn.addEventListener('click', function () {
                if (unavailable() || !panel.isConnected) return;
                invalidate(); host.replaceChildren();
                invalidateCandidatePreview = syncCandidateControls = function () {};
                if (originButton.isConnected) originButton.focus();
              });
              checks.forEach(function (entry) {
                entry.check.addEventListener('change', invalidate);
              });
              invalidateCandidatePreview = invalidate;
              syncCandidateControls = function () {
                var blocked = unavailable();
                [previewBtn, closeBtn].concat(checks.map(function (entry) { return entry.check; }))
                  .forEach(function (control) { control.disabled = blocked; });
                loadBtn.disabled = blocked || !snapshot;
              };
              host.replaceChildren(panel);
              syncCandidateControls();
              panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            }

            lyricBtn.addEventListener('click', function () {
              if (busy || workflowBusy()) return;
              invalidateCandidatePreview();
              busy = true;
              updatePictureBusy();
              lyricBtn.disabled = true;
              lyricBtn.textContent = '搜索歌词…';
              post('/api/tools/music-tag/lyric/search', {
                rel: row.rel, title: inputs.title.value,
                artist: inputs.artist.value
              }).then(function (result) {
                watchJob(jobHost, result.job, function (job) {
                  var outcome = job.result || {};
                  var candidates = outcome.candidates || [];
                  invalidateCandidatePreview();
                  invalidateCandidatePreview = syncCandidateControls = function () {};
                  if (!candidates.length) {
                    lyricHost.replaceChildren(empty('没有找到歌词候选。'));
                    return;
                  }
                  var list = h('div');
                  var candidateHost = h('div');
                  candidates.forEach(function (cand) {
                    var textFields = fieldSchema.filter(function (field) {
                      return field.type === 'str' && ['title', 'artist', 'album'].indexOf(field.name) >= 0
                        && inputs[field.name] && Object.prototype.hasOwnProperty.call(cand, field.name)
                        && typeof cand[field.name] === 'string';
                    }).map(function (field) {
                      return { key: field.name, label: field.label || field.name, next: cand[field.name] };
                    });
                    var textCandidateBtn = h('button', { class: 'btn mini', type: 'button' }, '预览标签');
                    textCandidateBtn.addEventListener('click', function () {
                      if (!activeEditor() || outcome.rel !== row.rel) return;
                      showCandidateText(textFields, candidateHost, textCandidateBtn);
                    });
                    var useBtn = h('button', { class: 'btn mini', type: 'button' },
                      '使用');
                    useBtn.addEventListener('click', function () {
                      if (busy || workflowBusy()) return;
                      if (Object.prototype.hasOwnProperty.call(musicTagDrafts[draftKey(row.rel)] || {}, 'lyrics')) {
                        toast('当前文件有歌词草稿，请先写入标签或清空当前目录草稿，再使用歌词候选', 'info');
                        return;
                      }
                      if (pictureEditor && (pictureEditor.isDirty() || pictureEditor.isReading())) {
                        toast('请先写入或取消图片修改，再使用歌词候选', 'info');
                        return;
                      }
                      busy = true;
                      updatePictureBusy();
                      useBtn.disabled = true;
                      post('/api/tools/music-tag/lyric/apply', {
                        rel: row.rel, source: cand.source,
                        source_id: cand.source_id,
                        title: outcome.query ? outcome.query.title : '',
                        artist: outcome.query ? outcome.query.artist : ''
                      }).then(function (applied) {
                        watchJob(jobHost, applied.job, function (done) {
                          var data = done.result || {};
                          lyrics.value = data.lyrics || '';
                          persistedFields.lyrics = lyrics.value;
                          invalidateText();
                          if (pictureEditor) pictureEditor.reload();
                          toast(data.summary || '歌词已写入', 'success');
                        }, {
                          onSettled: function (failed) {
                            busy = false;
                            updatePictureBusy();
                            useBtn.disabled = false;
                            if (failed.status === 'error') {
                              toast('写入失败：' + (failed.error || ''), 'error');
                            }
                          }
                        });
                      }).catch(function (error) {
                        busy = false;
                        updatePictureBusy();
                        useBtn.disabled = false;
                        toast('写入失败：' + error.message, 'error');
                      });
                    });
                    list.appendChild(h('div', { class: 'toolbar', style: 'margin-top:4px;min-width:0' },
                      h('span', { class: 'badge' }, cand.source),
                      h('span', { class: 'ellipsis', style: 'flex:1;min-width:0;overflow-wrap:anywhere' },
                        cand.title + ' · ' + (cand.artist || '-')
                        + (cand.album ? ' · ' + cand.album : '')),
                      activeEditor() && outcome.rel === row.rel && textFields.length ? textCandidateBtn : null, useBtn));
                  });
                  lyricHost.replaceChildren(
                    h('div', { class: 'muted small', style: 'margin-top:8px' },
                      '歌词候选 · ' + candidates.length + ' 个'), list, candidateHost);
                }, {
                  onSettled: function (job) {
                    busy = false;
                    updatePictureBusy();
                    lyricBtn.disabled = false;
                    lyricBtn.textContent = '抓取歌词';
                    if (job.status === 'error') {
                      toast('搜索失败：' + (job.error || '未知错误'), 'error');
                    }
                  }
                });
              }).catch(function (error) {
                busy = false;
                updatePictureBusy();
                lyricBtn.disabled = false;
                lyricBtn.textContent = '抓取歌词';
                toast('搜索失败：' + error.message, 'error');
              });
            });

            editorHost.replaceChildren(
              h('div', { class: 'card', style: 'margin-bottom:12px' },
                h('div', { class: 'row-title', style: 'margin-bottom:8px' },
                  '编辑标签 · ' + row.name),
                grid,
                h('div', { class: 'muted small', style: 'margin:10px 0 4px' },
                  '歌词'),
                lyrics,
                h('div', { class: 'toolbar', style: 'margin-top:8px' },
                  lyricBtn, historyBtn, encodingBtn, draftBtn, saveBtn),
                h('div', { class: 'toolbar', style: 'margin-top:8px' }, textBtn, xlsxBtn, manualBtn, settingsBtn),
                h('div', { class: 'toolbar', style: 'margin-top:8px' },
                  pictureBtn, coverBtn,
                  h('span', { class: 'muted small' },
                    '写入前会自动记录标签历史。')),
                pictureHost, lyricHost, historyHost, encodingHost, textHost, draftHost, workflowHost));
            updatePictureBusy();
            var settingsObserver = new MutationObserver(function () {
              if (!activeEditor()) { settingsObserver.disconnect(); document.removeEventListener('music-tag-settings-state', settingsStateChanged); }
            });
            function settingsStateChanged() { if (activeEditor()) updatePictureBusy(); }
            document.addEventListener('music-tag-settings-state', settingsStateChanged);
            settingsObserver.observe(document.documentElement, { childList: true, subtree: true });
            editorHost.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          }).catch(function (error) {
            if (!activeEditor()) return;
            setError(editorHost, error, function () { openEditor(row); });
          });
      }

      if (!files.length) selected = '';
      renderFiles();
      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '音乐目录 · ' + fmtNumber(data.total)
          + (data.truncated ? '（初次载入 ' + fmtNumber((data.files || []).length) + ' 个）' : '')),
        h('div', { class: 'toolbar' },
          relInput, addFileBtn, addFolderBtn,
          h('span', { style: 'flex:1' }),
          h('span', { class: 'muted small ellipsis', title: data.root,
            style: 'max-width:100%;overflow-wrap:anywhere' }, '音乐目录：' + (data.root || '-'))),
        h('div', { class: 'muted small', style: 'margin-top:6px' },
          '点表格行打开编辑器；路径只能是音乐目录内的相对路径。')));
      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '音乐文件'),
        h('div', { class: 'toolbar' }, matchButton, renameButton, unlockButton),
        h('div', { class: 'toolbar', style: 'margin:8px 0' }, selectionStatus, clearDraftBtn),
        tableHost));
      root.appendChild(matchHost);
      root.appendChild(renameHost);
      root.appendChild(unlockHost);
      root.appendChild(editorHost);
      root.appendChild(jobHost);

      var history = (data.history || []).slice();
      var historyCard = h('div', { class: 'card', style: 'min-width:0' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' },
          '标签历史 · ' + fmtNumber(history.length) + ' 条'));
      root.appendChild(historyCard);
      if (!history.length) {
        historyCard.appendChild(empty('暂无标签历史。写入标签后会自动记录快照。'));
      } else {
        var historyHost = h('div');
        historyCard.appendChild(historyHost);
        var historyColumns = [{ key: 'time', label: '时间' }, { key: 'file', label: '文件' },
          { key: 'title', label: '标题' }, { key: 'artist', label: '艺术家' }, { key: 'album', label: '专辑' }];
        var historySort = { order: '', asc: true };
        var historyWidths = [];
        var compactHistory = historyHost.clientWidth < 680;
        var historyViewKey = compactHistory ? 'compact' : '';
        var automaticHistoryView = true;
        var historyVersion = 0;
        function currentHistory(version) {
          return root.isConnected && historyHost.isConnected && state.route === 'music_tag'
            && generation === musicTagRenderGeneration && (version == null || version === historyVersion);
        }
        function drawTagHistory(focusKey, focusSelect) {
          if (!currentHistory()) return;
          var version = ++historyVersion;
          var columns = historyColumns.filter(function (column) {
            return !historyViewKey || column.key === 'time' || column.key === 'file' || column.key === historyViewKey;
          });
          var fieldSelect = h('select', { class: 'select', 'aria-label': '历史显示字段' });
          [{ key: 'compact', label: '紧凑显示' }, { key: 'title', label: '标题' },
            { key: 'artist', label: '艺术家' }, { key: 'album', label: '专辑' },
            { key: '', label: '全部字段' }].forEach(function (view) {
              fieldSelect.appendChild(h('option', { value: view.key, selected: historyViewKey === view.key }, view.label));
            });
          fieldSelect.addEventListener('change', function () {
            if (!currentHistory(version)) return;
            historyViewKey = fieldSelect.value; automaticHistoryView = false;
            historySort = { order: '', asc: true }; historyWidths = [];
            drawTagHistory(null, true);
          });
          var head = h('tr');
          var focusButton = null;
          columns.forEach(function (column) {
            var active = historySort.order === column.key;
            var button = h('button', { class: 'btn ghost mini', type: 'button', title: column.label,
              style: 'max-width:100%;padding:3px 0;overflow:hidden;text-overflow:ellipsis;vertical-align:top',
              onclick: function () {
                if (!currentHistory(version)) return;
                cycleSort(historySort, column.key); drawTagHistory(column.key);
              }
            }, column.label + (active ? (historySort.asc ? ' ↑' : ' ↓') : ''));
            if (focusKey === column.key) focusButton = button;
            head.appendChild(h('th', { 'aria-sort': active
              ? (historySort.asc ? 'ascending' : 'descending') : 'none' }, button));
          });
          var body = h('tbody');
          sortRows(history, historyColumns, historySort).forEach(function (row) {
            var tr = h('tr');
            columns.forEach(function (column) {
              var value = row[column.key];
              var text = value == null || value === '' ? '-' : String(value);
              tr.appendChild(h('td', { class: 'ellipsis', title: text }, text));
            });
            body.appendChild(tr);
          });
          var table = h('table', { class: 'db-table music-tag-history-table', 'aria-label': '已载入标签历史',
            style: 'min-width:0;table-layout:fixed' }, h('thead', null, head), body);
          var wrap = h('div', { class: 'table-wrap' }, table);
          var footer = h('div', { class: 'toolbar', style: 'margin-top:8px' },
            h('span', { class: 'muted small' }, '已载入 ' + history.length + ' 条，最多 60 条；排序仅作用于此列表。'),
            h('span', { class: 'spacer' }));
          historyHost.replaceChildren(h('div', { class: 'toolbar', style: 'margin-bottom:8px' },
            h('label', { class: 'check' }, '显示字段', fieldSelect)), wrap, footer);
          // Detached width controls retain only their own table and array.
          var widths = historyWidths.slice();
          historyWidths = widths;
          columnTools(table, footer, columns, history, widths,
            { menuHost: wrap, allowHorizontalScroll: !historyViewKey && compactHistory });
          if (focusSelect) fieldSelect.focus();
          else if (focusButton) focusButton.focus();
        }
        drawTagHistory();
        if (typeof ResizeObserver !== 'undefined') {
          var historyResize = new ResizeObserver(function () {
            if (!currentHistory()) { historyResize.disconnect(); return; }
            var compact = historyHost.clientWidth < 680;
            if (compact === compactHistory) return;
            compactHistory = compact; historyWidths = [];
            if (automaticHistoryView) {
              historyViewKey = compact ? 'compact' : '';
              historySort = { order: '', asc: true };
            }
            drawTagHistory();
          });
          historyResize.observe(historyHost);
        }
      }
      if (typeof ResizeObserver !== 'undefined') {
        var fileResize = new ResizeObserver(function () {
          if (!tableHost.isConnected || state.route !== 'music_tag' || generation !== musicTagRenderGeneration) {
            fileResize.disconnect();
            return;
          }
          var compact = tableHost.clientWidth < 680;
          if (compact === compactFiles) return;
          compactFiles = compact;
          if (automaticFileView) fileViewKey = compact ? 'title' : '';
          fileWidths = [];
          fileSort = { order: '', asc: true };
          renderFiles();
        });
        fileResize.observe(tableHost);
      }
    }).catch(function (error) {
      if (!root.isConnected || state.route !== 'music_tag' || generation !== musicTagRenderGeneration) return;
      setError(root, error, function () { renderMusicTag(root); });
    });
  }

  function renderDesktopOnly(host, title, message) {
    host.replaceChildren(h('div', { class: 'card' },
      h('div', { class: 'row-title' }, title),
      h('div', { class: 'muted small', style: 'margin-top:8px' }, message)));
  }

  function renderCertificates(host) {
    var page = h('div');
    var tabs = h('div', { class: 'tabs' });
    var recordsPanel = h('div');
    var desktopPanel = h('div', { class: 'hidden' });
    var recordsTab = h('button', { class: 'tab active', type: 'button' }, '证书记录');
    var desktopTab = h('button', { class: 'tab', type: 'button' }, '证书信息');
    function selectTab(records) {
      recordsPanel.classList.toggle('hidden', !records);
      desktopPanel.classList.toggle('hidden', records);
      recordsTab.classList.toggle('active', records);
      desktopTab.classList.toggle('active', !records);
    }
    recordsTab.addEventListener('click', function () { selectTab(true); });
    desktopTab.addEventListener('click', function () { selectTab(false); });
    tabs.appendChild(desktopTab);
    tabs.appendChild(recordsTab);
    renderDesktopOnly(desktopPanel, '证书信息',
      '证书字段编辑、自绘模板和图片合成请在桌面端使用；已保存的证书记录可在本页批量加密导出。');
    page.appendChild(tabs);
    page.appendChild(recordsPanel);
    page.appendChild(desktopPanel);
    host.replaceChildren(page);
    setLoading(recordsPanel, '正在读取证书记录…');
    api('/api/certificates/history').then(function (data) {
      if (!page.isConnected) return;
      var records = data.records || [];
      var maxRecords = Number(data.max_records) || 42;
      var selected = new Set();
      var currentPage = 1;
      var busy = false;
      var exportId = '';
      var pollTimer = null;
      var query = h('input', { class: 'input grow', type: 'search',
        placeholder: '按作品 / 认证号筛选', 'aria-label': '筛选证书记录' });
      var selectAll = h('button', { class: 'btn', type: 'button', title: '全选当前筛选结果，保留筛选外已选记录' }, '全选结果');
      var clear = h('button', { class: 'btn', type: 'button', title: '取消全部已选记录，包含筛选外记录' }, '取消选择');
      var count = h('span', { class: 'muted small', role: 'status' });
      var exportButton = h('button', { class: 'btn primary', type: 'button', disabled: true }, '加密导出');
      var cancelButton = h('button', { class: 'btn hidden', type: 'button' }, '取消导出');
      var list = h('div', { class: 'artifact-list' });
      var pagination = h('div', { class: 'toolbar', style: 'margin-top:8px' });
      var status = h('div', { class: 'small', role: 'status', style: 'margin-top:8px' });
      var bar = h('div', { class: 'progress is-indeterminate hidden', role: 'progressbar',
        'aria-label': '证据包导出进度', 'aria-valuemin': '0', 'aria-valuemax': '100' }, h('i'));
      var card = h('div', { class: 'card' },
        h('div', { class: 'toolbar', style: 'margin-bottom:8px' }, query, selectAll, clear),
        list, pagination,
        h('div', { class: 'toolbar', style: 'margin-top:8px' }, count,
          h('span', { class: 'spacer' }), cancelButton, exportButton), bar, status,
        h('div', { class: 'muted small', style: 'margin-top:8px' },
          '所选记录合并为一个 AES-256 加密 ZIP，每条记录单独归档；每次最多 '
          + maxRecords + ' 条，整包不超过 128 个条目、64 MiB。旧记录缺少的材料会在清单中注明。'));
      recordsPanel.replaceChildren(card);
      if (!data.available) status.textContent = '加密导出组件不可用，请在全局设置中检查依赖后重试。';

      function filtered() {
        var text = query.value.trim().toLocaleLowerCase();
        return records.filter(function (record) {
          return !text || [record.title, record.archive_no].join(' ').toLocaleLowerCase().indexOf(text) >= 0;
        });
      }
      function syncSelection() {
        var visible = new Set(filtered().map(function (record) { return record.id; }));
        var hiddenCount = Array.from(selected).filter(function (id) { return !visible.has(id); }).length;
        count.textContent = '已选 ' + selected.size + ' / ' + records.length + ' 条'
          + (hiddenCount ? '（含筛选外 ' + hiddenCount + ' 条）' : '');
        exportButton.disabled = busy || !!exportId || !data.available || selected.size === 0;
        clear.disabled = busy || selected.size === 0;
        selectAll.disabled = busy || filtered().length === 0;
        query.disabled = busy;
      }
      function draw() {
        var matches = filtered();
        var pages = Math.max(1, Math.ceil(matches.length / 200));
        currentPage = Math.min(currentPage, pages);
        list.replaceChildren();
        if (!matches.length) {
          list.appendChild(empty(records.length ? '当前筛选没有匹配记录，清空筛选后可查看全部。'
            : '还没有证书记录，请先在桌面端生成证书。'));
        }
        matches.slice((currentPage - 1) * 200, currentPage * 200).forEach(function (record) {
          var check = h('input', { type: 'checkbox', checked: selected.has(record.id), disabled: busy,
            'aria-label': '选择证书记录：' + (record.title || record.archive_no || '未命名作品') });
          check.addEventListener('change', function () {
            if (check.checked) {
              if (selected.size >= maxRecords) {
                check.checked = false;
                status.textContent = '每次最多导出 ' + maxRecords + ' 条，请先清除部分选择。';
              } else selected.add(record.id);
            } else selected.delete(record.id);
            syncSelection();
          });
          list.appendChild(h('label', { class: 'artifact-row', style: 'align-items:flex-start;padding:8px 0' },
            check, h('div', { style: 'flex:1;min-width:0' },
              h('div', { class: 'ellipsis', title: record.title || '' }, record.title || '未命名作品'),
              h('div', { class: 'muted small' }, (record.archive_no || '未编号') + ' · 修订 '
                + (record.revision || 1) + ' · ' + fmtTime(record.saved_at)),
              h('div', { class: 'muted small' }, '候选附件 ' + (record.file_count || 0)
                + ' 个；' + (record.warnings || []).join(' ')))));
        });
        pager(pagination, currentPage, pages, matches.length, function (number) {
          if (!busy) { currentPage = number; draw(); }
        });
        pagination.querySelectorAll('button').forEach(function (button) { button.disabled = busy || button.disabled; });
        syncSelection();
      }
      query.addEventListener('input', function () { currentPage = 1; draw(); });
      selectAll.addEventListener('click', function () {
        var ids = filtered().map(function (record) { return record.id; });
        var combined = new Set(Array.from(selected).concat(ids));
        if (combined.size > maxRecords) {
          status.textContent = '当前选择合计 ' + combined.size + ' 条，超过每次 ' + maxRecords
            + ' 条上限；请缩小筛选范围或清除部分选择后重试。';
          return;
        }
        selected = combined;
        draw();
      });
      clear.addEventListener('click', function () { selected.clear(); draw(); });

      function downloadBundle(payload) {
        var headers = { 'Content-Type': 'application/json' };
        if (token) headers['X-WebUI-Token'] = token;
        return fetch('/api/certificates/evidence/export', {
          method: 'POST', headers: headers, body: JSON.stringify(payload), cache: 'no-store'
        }).then(function (response) {
          if (response.status === 403) clearStaleSession();
          if (!response.ok) return response.json().catch(function () { return {}; }).then(function (error) {
            throw new Error(error.error || '导出未能完成，请重试');
          });
          return response.blob().then(function (blob) {
            var disposition = response.headers.get('Content-Disposition') || '';
            var name = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
            var filename = 'certificate-evidence.zip';
            if (name) { try { filename = decodeURIComponent(name[1]); } catch (ignore) {} }
            var url = URL.createObjectURL(blob);
            var link = h('a', { href: url, download: filename });
            document.body.appendChild(link);
            link.click();
            link.remove();
            setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
          });
        });
      }
      function pollProgress() {
        if (!busy || !exportId || !page.isConnected) return;
        api('/api/certificates/evidence/progress?export_id=' + encodeURIComponent(exportId))
          .then(function (progress) {
            if (!busy) return;
            var total = Number(progress.total) || 0;
            var done = Number(progress.done) || 0;
            bar.classList.toggle('is-indeterminate', !total);
            var percent = total ? Math.min(100, Math.floor(done / total * 100)) : 0;
            bar.firstChild.style.width = percent + '%';
            if (total) bar.setAttribute('aria-valuenow', String(percent));
            else bar.removeAttribute('aria-valuenow');
            status.textContent = progress.status === 'cancelling' ? '取消中…'
              : total ? '加密导出中：' + done + ' / ' + total : '正在核验证书记录与附件…';
          }).catch(function () {
            if (busy) status.textContent = '暂时无法读取进度，导出请求仍在等待；可重试取消。';
          }).finally(function () {
            if (busy && page.isConnected) pollTimer = setTimeout(pollProgress, 500);
          });
      }
      cancelButton.addEventListener('click', function () {
        if (!exportId) return;
        cancelButton.disabled = true;
        post('/api/certificates/evidence/cancel', { export_id: exportId }).then(function (result) {
          if (!busy) {
            exportId = '';
            cancelButton.classList.add('hidden');
            status.textContent = result.cancelled ? '导出会话已取消，可以重新导出。' : '导出会话已结束，可以重新导出。';
            syncSelection();
          } else status.textContent = result.cancelled ? '取消中…' : '证据包已生成，正在接收文件。';
        }).catch(function (error) {
          status.textContent = '取消未确认：' + error.message + '；导出请求仍在等待，请重试。';
          cancelButton.disabled = false;
        });
      });
      function beginExport(ids, password) {
        busy = true;
        exportId = '';
        var keepSession = false;
        bar.classList.remove('hidden');
        bar.classList.add('is-indeterminate');
        cancelButton.classList.remove('hidden');
        cancelButton.disabled = true;
        status.textContent = '正在准备加密导出…';
        draw();
        post('/api/certificates/evidence/prepare', {}).then(function (prepared) {
          exportId = prepared.export_id;
          cancelButton.disabled = false;
          pollProgress();
          var payload = { ids: ids, password: password, confirmed: true, export_id: exportId };
          password = '';
          return downloadBundle(payload);
        }).then(function () {
          status.textContent = '已完成：' + ids.length + ' 条证书记录的加密证据包已交给浏览器保存；请保管好密码。';
        }).catch(function (error) {
          var failure = '证据导出失败：' + error.message + '；请检查所选记录后重试。';
          if (!exportId) { status.textContent = failure; return; }
          // A failed download may never have reached the export endpoint. Release
          // its reservation, or retain its ID so the user can retry cancellation.
          return post('/api/certificates/evidence/cancel', { export_id: exportId }).then(function (result) {
            status.textContent = error.message === '已取消证据导出' && result.cancelled
              ? '已取消证据导出，未保存文件。' : failure;
          }).catch(function (cancelError) {
            keepSession = true;
            status.textContent = '证据导出未完成：' + error.message + '；取消未确认：'
              + cancelError.message + '。请点击“取消导出”重试，确认后可重新导出。';
          });
        }).finally(function () {
          password = '';
          busy = false;
          if (!keepSession) exportId = '';
          clearTimeout(pollTimer);
          cancelButton.classList.toggle('hidden', !keepSession);
          cancelButton.disabled = false;
          bar.classList.add('hidden');
          draw();
        });
      }
      function confirmExport() {
        if (busy || !selected.size) return;
        var ids = records.filter(function (record) { return selected.has(record.id); })
          .map(function (record) { return record.id; });
        var overlay = h('div', { class: 'preview-overlay', role: 'dialog', 'aria-modal': 'true',
          'aria-label': '加密导出证据' });
        var form = h('form', { class: 'preview-box', style: 'width:720px;max-width:100%;min-width:0' });
        var password = h('input', { class: 'input', type: 'password', autocomplete: 'new-password',
          minlength: '12', maxlength: '128', required: true, 'aria-label': '导出密码', style: 'width:100%' });
        var confirmation = h('input', { class: 'input', type: 'password', autocomplete: 'new-password',
          minlength: '12', maxlength: '128', required: true, 'aria-label': '确认密码', style: 'width:100%' });
        var error = h('div', { class: 'small', role: 'status' });
        var cancel = h('button', { class: 'btn', type: 'button' }, '取消');
        var submit = h('button', { class: 'btn primary', type: 'submit' }, '加密导出 ' + ids.length + ' 条');
        var previousFocus = document.activeElement;
        function close() {
          password.value = '';
          confirmation.value = '';
          document.removeEventListener('keydown', onKey);
          overlay.remove();
          if (previousFocus && previousFocus.isConnected) previousFocus.focus();
        }
        function onKey(event) {
          if (event.key === 'Escape') { event.preventDefault(); close(); }
          if (event.key === 'Tab') {
            if (event.shiftKey && document.activeElement === password) {
              event.preventDefault(); submit.focus();
            } else if (!event.shiftKey && document.activeElement === submit) {
              event.preventDefault(); password.focus();
            }
          }
        }
        cancel.addEventListener('click', close);
        form.addEventListener('submit', function (event) {
          event.preventDefault();
          if (password.value.length < 12 || password.value.length > 128 || !password.value.trim()) {
            error.textContent = '密码需为 12–128 个字符，不能全为空白。'; password.focus(); return;
          }
          if (password.value !== confirmation.value) {
            error.textContent = '两次输入的密码不一致，请重新输入。'; confirmation.focus(); return;
          }
          var secret = password.value;
          close();
          beginExport(ids, secret);
          secret = '';
        });
        var titles = records.filter(function (record) { return selected.has(record.id); })
          .slice(0, 4).map(function (record) { return record.title || record.archive_no || '未命名作品'; });
        form.appendChild(h('div', { class: 'preview-caption' }, '加密导出证据'));
        form.appendChild(h('div', { style: 'padding:12px;overflow:auto;min-height:0;display:grid;gap:12px' },
          h('div', null, '将导出所选 ' + ids.length + ' 条证书记录，合并为一个加密证据包。'),
          h('div', { class: 'muted small' }, titles.join(' / ') + (ids.length > 4 ? ' 等' : '')),
          h('label', null, '导出密码 *', password), h('label', null, '确认密码 *', confirmation),
          error, h('div', { class: 'muted small' },
            '* 为必填。软件不保存密码，也无法找回。旧记录缺失的材料会注明；包内每条记录的内容与附件分别归档。')));
        form.appendChild(h('div', { style: 'padding:12px;display:flex;gap:8px;justify-content:flex-end' }, cancel, submit));
        overlay.appendChild(form);
        document.body.appendChild(overlay);
        document.addEventListener('keydown', onKey);
        password.focus();
      }
      exportButton.addEventListener('click', confirmExport);
      draw();
    }).catch(function (error) {
      if (page.isConnected) setError(recordsPanel, error, function () { renderCertificates(host); });
    });
  }

  function renderPerformance(root) {
    setLoading(root, '正在读取本机性能读数…');
    api('/api/performance').then(function (data) {
      root.replaceChildren();
      var cpu = data.cpu || {};
      var mem = data.memory || {};
      var proc = data.process || {};
      var settings = data.settings || {};
      var options = h('div', { class: 'toolbar', style: 'margin-bottom:8px' });
      Object.keys(data.fields || {}).forEach(function (name) {
        var field = data.fields[name];
        var input = h('input', { type: 'checkbox', name: name,
          checked: settings[name] == null ? field.default : settings[name] });
        options.appendChild(h('label', { class: 'check' }, input, field.label));
        input.addEventListener('change', function () {
          var previous = settings[name];
          var payload = {};
          payload[name] = input.checked;
          input.disabled = true;
          post('/api/performance/settings', payload).then(function (saved) {
            settings[name] = saved[name];
            input.checked = saved[name];
            toast('已保存，下次启动桌面软件时生效', 'success');
          }).catch(function (error) {
            input.checked = previous;
            toast('保存自动监控设置失败：' + error.message + '，请重试', 'error');
          }).finally(function () { input.disabled = false; });
        });
      });
      root.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
        options,
        h('div', { class: 'toolbar' },
          ['开始检测', '停止检测', '记录标记', 'Python 快照', '导出报告']
            .map(function (text) {
              return h('button', {
                class: 'btn', type: 'button', disabled: true
              }, text);
            }),
          h('span', { class: 'muted small' },
            '实时采样与快照在桌面端操作；已保存报告可在下方下载'))));
      var cards = h('div', {
        class: 'grid cols-4', style: 'margin-bottom:12px'
      });
      cards.appendChild(statCard('CPU',
        cpu.percent == null ? '-' : cpu.percent + '%',
        (cpu.cores || '-') + ' 逻辑核'));
      cards.appendChild(statCard('内存',
        mem.percent == null ? '-' : Math.round(mem.percent * 10) / 10 + '%',
        fmtBytes(mem.used || 0) + ' / ' + fmtBytes(mem.total || 0)));
      cards.appendChild(statCard('当前服务进程',
        'PID ' + (proc.pid || '-'),
        'RSS ' + fmtBytes(proc.rss || 0) + ' · 私有 '
          + fmtBytes(proc.private || 0)));
      cards.appendChild(statCard('线程 / Python',
        fmtNumber(proc.threads || 0) + ' 线程',
        'Python ' + (proc.python || '-')));
      root.appendChild(cards);

      var disks = data.disks || [];
      var diskCard = h('div', { class: 'card', style: 'margin-bottom:12px' },
        h('div', { class: 'row-title', style: 'margin-bottom:8px' }, '磁盘'));
      if (!disks.length) {
        diskCard.appendChild(empty('未读取到磁盘信息。'));
      } else {
        var head = h('tr', null,
          h('th', null, '分卷'), h('th', { class: 'num' }, '已用'),
          h('th', { class: 'num' }, '可用'), h('th', { class: 'num' }, '总量'),
          h('th', { class: 'num' }, '占比'));
        var body = h('tbody');
        disks.forEach(function (disk) {
          body.appendChild(h('tr', null,
            h('td', null, disk.mount),
            h('td', { class: 'num' }, fmtBytes(disk.used)),
            h('td', { class: 'num' }, fmtBytes(disk.free)),
            h('td', { class: 'num' }, fmtBytes(disk.total)),
            h('td', { class: 'num' },
              disk.percent == null ? '-' : disk.percent + '%')));
        });
        diskCard.appendChild(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' },
            h('thead', null, head), body)));
      }
      root.appendChild(diskCard);
      root.appendChild(h('div', { class: 'muted small', style: 'margin-top:8px' },
        data.note || ''));
      var reportHost = h('div');
      root.appendChild(reportHost);
      window.PerformanceReports.mount(reportHost, { api: api, withToken: withToken, h: h,
        fmtBytes: fmtBytes, cycleSort: cycleSort, sortRows: sortRows });
    }).catch(function (error) {
      setError(root, error, function () { renderPerformance(root); });
    });
  }

  function renderRecord(host) {
    host.replaceChildren();
    setLoading(host, '正在读取录制状态…');
    Promise.all([
      api('/api/record/overview'),
      api('/api/record/bridge')
    ]).then(function (results) {
      var data = results[0];
      var bridge = results[1] || {};
      host.replaceChildren();
      var connected = !!bridge.connected;
      // 以本地配置（含 0 主播的六个平台）为底，连着桌面控制桥时用它的主播覆盖
      var platforms = (data.platforms || []).map(function (item) {
        return { key: item.key, name: item.name, anchors: item.anchors || [] };
      });
      var byKey = {};
      platforms.forEach(function (item) { byKey[item.key] = item; });
      ((bridge.platforms) || []).forEach(function (item) {
        if (!item || !item.key) return;
        if (byKey[item.key]) byKey[item.key].anchors = item.anchors || [];
        else {
          byKey[item.key] = { key: item.key, name: item.name, anchors: item.anchors || [] };
          platforms.push(byKey[item.key]);
        }
      });
      if (!platforms.length) {
        host.appendChild(empty(
          '尚未配置录制主播。请先在桌面端「直播录制」页添加主播。'));
        return;
      }
      var keys = platforms.map(function (item) { return item.key; });
      if (keys.indexOf(state.record.platform) < 0) {
        state.record.platform = keys[0];
      }

      var allAnchors = [];
      platforms.forEach(function (platform) {
        platform.anchors.forEach(function (anchor) {
          allAnchors.push(Object.assign({ platform_key: platform.key }, anchor));
        });
      });
      var infoBar = h('div', { class: 'record-info muted small' });
      var tableHost = h('div');
      var busy = false;
      var selected = state.record.selected;

      function currentPlatform() {
        return platforms.filter(function (item) {
          return item.key === state.record.platform;
        })[0] || { anchors: [], name: '' };
      }

      function visibleRows() {
        return currentPlatform().anchors.map(function (anchor) {
          return Object.assign({ platform_key: state.record.platform }, anchor);
        });
      }

      function updateInfo() {
        var rows = visibleRows();
        var monitoring = rows.filter(function (item) {
          return item.monitoring;
        }).length;
        var recording = rows.filter(function (item) {
          return item.recording;
        }).length;
        infoBar.textContent = '共 ' + rows.length + ' 个主播 · 监控 '
          + monitoring + ' · 录制中 ' + recording + ' · '
          + (connected ? '桌面控制通道已连接' : '只读：桌面程序未运行');
      }

      function control(item, action, text, after) {
        if (busy) return;
        if (!window.confirm('确认对「' + (item.name || item.room) + '」执行「'
          + text + '」？')) {
          return;
        }
        busy = true;
        post('/api/record/control', {
          platform: item.platform_key, room: item.room, action: action
        }).then(function () {
          toast('操作成功', 'success');
          busy = false;
          if (after) after();
          else renderRecord(host);
        }).catch(function (error) {
          busy = false;
          toast('操作失败：' + error.message, 'error');
        });
      }

      function targetsFor(action) {
        var rows = visibleRows();
        if (selected.size) {
          rows = rows.filter(function (item) {
            return selected.has(item.platform_key + '|' + item.room);
          });
        }
        return rows.filter(function (item) {
          if (action === 'start_monitor') return !item.monitoring;
          if (action === 'stop_monitor') return item.monitoring;
          return item.recording;
        });
      }

      function bulkAction(action, label) {
        if (!connected || busy) return;
        var targets = targetsFor(action);
        if (!targets.length) {
          toast('没有可' + label + '的主播', 'warning');
          return;
        }
        if (!window.confirm('将对 ' + targets.length + ' 个主播执行「' + label
          + '」（未勾选时作用于本平台全部主播），继续？')) {
          return;
        }
        busy = true;
        var index = 0;
        var ok = 0;
        var fail = 0;
        function next() {
          if (index >= targets.length) {
            busy = false;
            toast('完成：成功 ' + ok + '，失败 ' + fail,
              fail ? 'warning' : 'success');
            renderRecord(host);
            return;
          }
          var item = targets[index++];
          post('/api/record/control', {
            platform: item.platform_key, room: item.room, action: action
          }).then(function () { ok += 1; next(); })
            .catch(function () { fail += 1; next(); });
        }
        next();
      }

      var monitorBtn = h('button', {
        class: 'btn primary', type: 'button', disabled: !connected,
        onclick: function () { bulkAction('start_monitor', '开启监控'); }
      }, '开启监控录制');
      var stopRecordBtn = h('button', {
        class: 'btn', type: 'button', disabled: !connected,
        onclick: function () { bulkAction('stop_record', '停止录制'); }
      }, '一键停止录制');
      var stopMonitorBtn = h('button', {
        class: 'btn', type: 'button', disabled: !connected,
        onclick: function () { bulkAction('stop_monitor', '关闭监控'); }
      }, '关闭监控');
      var selectAllBtn = h('button', {
        class: 'btn ghost mini', type: 'button'
      }, '全选');
      var selectNoneBtn = h('button', {
        class: 'btn ghost mini', type: 'button'
      }, '取消');

      selectAllBtn.addEventListener('click', function () {
        visibleRows().forEach(function (item) {
          selected.add(item.platform_key + '|' + item.room);
        });
        draw();
      });
      selectNoneBtn.addEventListener('click', function () {
        selected.clear();
        draw();
      });

      var refreshBtn = h('button', {
        class: 'btn', type: 'button'
      }, '刷新状态');
      refreshBtn.addEventListener('click', function () {
        renderRecord(host);
      });

      var addBtn = h('button', {
        class: 'btn', type: 'button', disabled: !connected
      }, '添加主播');
      var importBtn = h('button', {
        class: 'btn', type: 'button', disabled: !connected
      }, '批量导入');

      addBtn.addEventListener('click', function () {
        if (!connected) {
          toast('需要桌面端保持运行，才能通过控制桥写入主播', 'warning');
          return;
        }
        var platform = currentPlatform();
        var roomInput = h('input', {
          class: 'input grow', placeholder: '房间号或直播间链接'
        });
        var nameInput = h('input', {
          class: 'input', placeholder: '主播名称（可留空，识别后自动填）',
          style: 'min-width:220px'
        });
        var remarkInput = h('input', {
          class: 'input', placeholder: '备注（可选）', style: 'min-width:160px'
        });
        var monCb = h('input', { type: 'checkbox', checked: true });
        var recCb = h('input', { type: 'checkbox' });
        var infoBox = h('div', {
          class: 'muted small', style: 'margin-top:8px'
        }, '填房间号后可点「识别」补全名称与开播状态；不识别也能直接添加。');
        var inspectBtn = h('button', { class: 'btn', type: 'button' }, '识别');
        var okBtn = h('button', {
          class: 'btn primary', type: 'button'
        }, '添加');
        var overlay = h('div', { class: 'preview-overlay' });
        overlay.addEventListener('click', function (event) {
          if (event.target === overlay) overlay.remove();
        });

        inspectBtn.addEventListener('click', function () {
          var room = roomInput.value.trim();
          if (!room) {
            toast('请先填写房间号或直播间链接', 'warning');
            return;
          }
          inspectBtn.disabled = true;
          infoBox.textContent = '识别中…';
          post('/api/record/inspect', {
            platform: platform.key, room: room
          }).then(function (info) {
            inspectBtn.disabled = false;
            roomInput.value = info.room || room;
            if (!nameInput.value.trim() && info.name) {
              nameInput.value = info.name;
            }
            infoBox.textContent = '识别成功：' + (info.name || '-')
              + ' · ' + (info.live ? '直播中' : '未开播')
              + (info.online ? ' · 在线 ' + fmtNumber(info.online) : '')
              + (info.title ? ' · ' + info.title : '')
              + (info.qualities && info.qualities.length
                ? ' · 清晰度：' + info.qualities.join(' / ') : '')
              + (info.stream ? '' : (' · ' + (info.error || '未取到直播流')));
          }).catch(function (error) {
            inspectBtn.disabled = false;
            infoBox.textContent = '识别失败：' + error.message
              + '（可以只填房间号直接添加）';
          });
        });

        okBtn.addEventListener('click', function () {
          var room = roomInput.value.trim();
          if (!room) {
            toast('请先填写房间号或直播间链接', 'warning');
            return;
          }
          okBtn.disabled = true;
          post('/api/record/add', {
            platform: platform.key, room: room,
            name: nameInput.value.trim(),
            remark: remarkInput.value.trim(),
            monitoring: monCb.checked,
            want_record: recCb.checked
          }).then(function (result) {
            overlay.remove();
            toast(result.message || '已添加', 'success');
            renderRecord(host);
          }).catch(function (error) {
            okBtn.disabled = false;
            toast('添加失败：' + error.message, 'error');
          });
        });

        overlay.appendChild(h('div', { class: 'preview-box' },
          h('div', { class: 'preview-caption' },
            h('span', null, '添加主播 · ' + (platform.name || platform.key)),
            h('button', {
              class: 'btn mini', type: 'button',
              onclick: function () { overlay.remove(); }
            }, '关闭')),
          h('div', { class: 'preview-body' },
            h('div', { class: 'toolbar' }, roomInput, inspectBtn),
            h('div', { class: 'toolbar', style: 'margin-top:8px' }, nameInput),
            h('div', { class: 'toolbar', style: 'margin-top:8px' }, remarkInput),
            h('div', { class: 'toolbar', style: 'margin-top:8px' },
              h('label', { class: 'check' }, monCb, ' 加入监控（检测开播）'),
              h('label', { class: 'check' }, recCb, ' 开播即录')),
            infoBox,
            h('div', { class: 'muted small', style: 'margin-top:8px' },
              '添加会写入桌面端的录制配置（桌面为唯一写入方），'
              + '需要桌面程序保持运行。'),
            h('div', { class: 'toolbar', style: 'margin-top:10px' },
              h('span', { style: 'flex:1' }), okBtn))));
        document.body.appendChild(overlay);
        roomInput.focus();
      });

      importBtn.addEventListener('click', function () {
        if (!connected) {
          toast('需要桌面端保持运行，才能通过控制桥写入主播', 'warning');
          return;
        }
        var platform = currentPlatform();
        var area = h('textarea', {
          class: 'textarea', rows: '8',
          placeholder: '每行一个房间号或直播间链接',
          style: 'width:100%;font-family:monospace;font-size:12px'
        });
        var okBtn = h('button', {
          class: 'btn primary', type: 'button'
        }, '导入');
        var overlay = h('div', { class: 'preview-overlay' });
        overlay.addEventListener('click', function (event) {
          if (event.target === overlay) overlay.remove();
        });
        okBtn.addEventListener('click', function () {
          if (!area.value.trim()) {
            toast('请先粘贴房间号', 'warning');
            return;
          }
          okBtn.disabled = true;
          post('/api/record/import', {
            platform: platform.key, text: area.value
          }).then(function (result) {
            overlay.remove();
            toast(result.message || '已导入', 'success');
            renderRecord(host);
          }).catch(function (error) {
            okBtn.disabled = false;
            toast('导入失败：' + error.message, 'error');
          });
        });
        overlay.appendChild(h('div', { class: 'preview-box' },
          h('div', { class: 'preview-caption' },
            h('span', null, '批量导入 · ' + (platform.name || platform.key)),
            h('button', {
              class: 'btn mini', type: 'button',
              onclick: function () { overlay.remove(); }
            }, '关闭')),
          h('div', { class: 'preview-body' }, area,
            h('div', { class: 'muted small', style: 'margin-top:8px' },
              '重复或无法识别的行会跳过；导入后默认加入监控。'),
            h('div', { class: 'toolbar', style: 'margin-top:10px' },
              h('span', { style: 'flex:1' }), okBtn))));
        document.body.appendChild(overlay);
        area.focus();
      });

      function draw() {
        var rows = visibleRows();
        updateInfo();
        if (!rows.length) {
          tableHost.replaceChildren(empty(
            '该平台暂无主播。请先在桌面端「直播录制」添加。'));
          return;
        }
        var columns = [
          { key: 'name', label: '主播名称' },
          { key: 'monitoring', label: '监控状态' },
          { key: 'want_record', label: '是否录制' },
          { key: 'recording', label: '录制中' },
          { key: 'remark', label: '备注' }
        ];
        var sorted = sortRows(rows, columns, state.record);
        var pageKeys = sorted.map(function (item) {
          return item.platform_key + '|' + item.room;
        });
        var allChecked = pageKeys.every(function (key) {
          return selected.has(key);
        });
        var headBox = h('input', { type: 'checkbox', checked: allChecked });
        headBox.addEventListener('change', function () {
          pageKeys.forEach(function (key) {
            if (headBox.checked) selected.add(key);
            else selected.delete(key);
          });
          draw();
        });
        var head = h('tr', null,
          h('th', { style: 'width:36px' }, headBox),
          h('th', { style: 'width:48px' }, '序号'));
        columns.forEach(function (column) {
          var mark = state.record.order === column.key
            ? (state.record.asc ? ' ↑' : ' ↓') : '';
          head.appendChild(h('th', {
            class: 'sortable',
            onclick: function () {
              cycleSort(state.record, column.key);
              draw();
            }
          }, column.label + mark));
        });
        head.appendChild(h('th', null, '操作'));
        var body = h('tbody');
        sorted.forEach(function (item, index) {
          var key = item.platform_key + '|' + item.room;
          var box = h('input', {
            type: 'checkbox', checked: selected.has(key)
          });
          box.addEventListener('change', function () {
            if (box.checked) selected.add(key);
            else selected.delete(key);
          });
          var actionCell = h('td', { style: 'white-space:nowrap' });
          if (connected) {
            actionCell.appendChild(h('button', {
              class: 'btn mini', type: 'button', style: 'margin-right:4px',
              onclick: function () {
                control(item, item.recording ? 'stop_record' : 'start_record',
                  item.recording ? '停止录制' : '开始录制');
              }
            }, item.recording ? '停止录制' : '开始录制'));
            actionCell.appendChild(h('button', {
              class: 'btn mini', type: 'button',
              onclick: function () {
                control(item, item.monitoring ? 'stop_monitor' : 'start_monitor',
                  item.monitoring ? '关闭监控' : '开启监控');
              }
            }, item.monitoring ? '关闭监控' : '开启监控'));
          } else {
            actionCell.appendChild(h('span', { class: 'muted small' }, '只读'));
          }
          body.appendChild(h('tr', null,
            h('td', null, box),
            h('td', { class: 'num' }, index + 1),
            h('td', { title: item.title || '' }, item.name || '-'),
            h('td', null, h('span', {
              class: 'badge ' + (item.monitoring ? 'ok' : '')
            }, item.monitoring ? '监控中' : '未监控')),
            h('td', null, item.want_record ? '是' : '否'),
            h('td', null, item.recording
              ? h('span', { class: 'badge ok' }, '录制中')
              : h('span', { class: 'muted small' }, '否')),
            h('td', { class: 'ellipsis' }, item.remark || '-'),
            actionCell));
        });
        tableHost.replaceChildren(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, head), body)));
      }

      var platBar = h('div', { class: 'record-platforms' });
      platforms.forEach(function (platform) {
        platBar.appendChild(h('button', {
          class: 'btn' + (platform.key === state.record.platform ? ' active' : ''),
          type: 'button',
          onclick: function () {
            state.record.platform = platform.key;
            selected.clear();
            renderRecord(host);
          }
        }, platform.name + '（' + platform.anchors.length + '）'));
      });
      platBar.appendChild(h('span', { class: 'muted small' },
        '各平台的列表与录制任务互相独立，切换不会中断录制'));

      host.appendChild(h('div', { class: 'toolbar' },
        monitorBtn, stopRecordBtn, stopMonitorBtn,
        h('span', { class: 'spacer' }), addBtn, importBtn,
        selectAllBtn, selectNoneBtn));
      host.appendChild(h('div', { class: 'toolbar' },
        h('span', { class: 'muted small' },
          '未勾选时批量操作作用于本平台全部主播；批量修改、录制设置、推送设置、'
          + '写时间码与弹幕姬仍在桌面端。'),
        h('span', { style: 'flex:1' }), refreshBtn));
      host.appendChild(infoBar);
      host.appendChild(tableHost);
      renderRecordingRepair(host, state.record.platform);
      host.appendChild(h('div', { class: 'card', style: 'margin-top:12px' },
        h('div', { class: 'card-title' }, '运行日志'),
        h('div', { class: 'muted small' },
          '运行日志由桌面端录制页实时输出；Web 端暂不提供，可在桌面端查看。')));
      host.appendChild(platBar);
      draw();
    }).catch(function (error) {
      setError(host, error, function () { renderRecord(host); });
    });
  }
  function renderRecordingRepair(host, platform) {
    var source = h('select', {
      class: 'select', 'aria-label': '待修复录制文件',
      style: 'width:100%;max-width:100%;min-width:0'
    });
    var confirmed = h('input', { type: 'checkbox' });
    var note = h('div', { class: 'muted small', style: 'margin:8px 0' },
      'FLV 修复标签和时间戳；TS 跳过损坏数据包并无损重封装。已丢失的画面或声音无法恢复。');
    var status = h('div', { class: 'muted small', role: 'status' });
    var jobHost = h('div');
    var refresh = h('button', { class: 'btn', type: 'button' }, '刷新文件');
    var run = h('button', { class: 'btn primary', type: 'button', disabled: true }, '开始修复');
    var busy = false;
    function updateRun() { run.disabled = busy || !source.value || !confirmed.checked; }
    source.addEventListener('change', function () {
      confirmed.checked = false;
      updateRun();
    });
    confirmed.addEventListener('change', updateRun);
    function loadSources() {
      refresh.disabled = true;
      source.disabled = true;
      run.disabled = true;
      confirmed.checked = false;
      status.textContent = '正在查找录制文件…';
      api('/api/record/repair/sources?platform=' + encodeURIComponent(platform))
        .then(function (data) {
          source.replaceChildren(h('option', { value: '' }, '选择已停止录制的文件'));
          (data.files || []).forEach(function (file) {
            source.appendChild(h('option', { value: file.rel, title: file.rel },
              file.rel + ' · ' + fmtBytes(file.size)));
          });
          status.textContent = data.files && data.files.length
            ? '已找到 ' + data.files.length + ' 个文件' + (data.truncated ? '（仅显示部分，请在桌面端选择其他文件）' : '')
            : '该平台录制目录中没有 FLV / TS 文件，录制结束后点「刷新文件」。';
          source.disabled = !data.files || !data.files.length;
          refresh.disabled = false;
          updateRun();
        }).catch(function (error) {
          source.replaceChildren();
          status.textContent = '查找录制文件失败：' + error.message + '，请重试。';
          refresh.disabled = false;
        });
    }
    refresh.addEventListener('click', loadSources);
    run.addEventListener('click', function () {
      if (busy || !source.value || !confirmed.checked) return;
      busy = true;
      updateRun();
      source.disabled = refresh.disabled = confirmed.disabled = true;
      function settled() {
        busy = false;
        source.disabled = refresh.disabled = confirmed.disabled = false;
        confirmed.checked = false;
        updateRun();
      }
      post('/api/record/repair', {
        platform: platform, rel: source.value, confirmed_stopped: true
      }).then(function (result) {
        watchJob(jobHost, result.job, null, {
          cancelable: true, indeterminate: true, onSettled: settled
        });
      }).catch(function (error) {
        status.textContent = '开始修复失败：' + error.message;
        settled();
      });
    });
    host.appendChild(h('div', { class: 'card', style: 'margin-top:12px' },
      h('div', { class: 'card-title' }, 'FLV / TS 修复'), note, source,
      h('label', { class: 'muted small', style: 'display:flex;align-items:center;gap:8px;margin-top:8px' },
        confirmed, '我已确认所选文件已停止录制（源文件保留，修复结果单独下载）'),
      h('div', { class: 'toolbar', style: 'margin-top:8px' },
        status, h('span', { class: 'spacer' }), refresh, run), jobHost));
    loadSources();
  }

  function kindLabel(kind) {
    var labels = { video: '视频', note: '图文', image: '图文', dynamic: '动态' };
    return labels[kind] || (kind || '-');
  }

  function platformLabel(platform) {
    var labels = { douyin: '抖音', bilibili: 'B站', weibo: '微博',
      kuaishou: '快手', xiaohongshu: '小红书', acfun: 'A站',
      tieba: '贴吧', zhihu: '知乎' };
    return labels[platform] || (platform || '-');
  }

  function dbColumnLabel(name) {
    var labels = {
      dedup_key: '去重键', fetched_at: '获取时间', kind: '类型', video_id: '作品 ID',
      title: '标题', author: '作者', publish_time: '发布时间', play_count: '播放',
      like_count: '点赞', comment_count: '评论', share_count: '分享',
      favorite_count: '收藏', danmaku_count: '弹幕', coin_count: '投币',
      duration: '时长', description: '正文', cover_url: '封面',
      video_url: '链接', tags: '标签', category: '分类', music: '音乐'
    };
    return labels[name] || name;
  }

  function renderLocal(host, summary) {
    host.replaceChildren();
    var listHost = h('div');
    var pagerHost = h('div', { class: 'pager' });
    var jobHost = h('div', { class: 'hidden' });
    var select = h('select', { class: 'select' });
    summary.categories.forEach(function (name) {
      select.appendChild(h('option', { value: name }, name));
    });
    if (!summary.categories.length) {
      host.appendChild(empty('暂无可浏览的本地分类目录。先在桌面端导出资源，或检查导出目录。'));
      return;
    }
    if (!state.assets.cat || summary.categories.indexOf(state.assets.cat) < 0) {
      state.assets.cat = summary.categories.indexOf('已获取数据') >= 0
        ? '已获取数据' : summary.categories[0];
      state.assets.localPage = 1;
    }
    select.value = state.assets.cat;
    var rescan = h('button', { class: 'btn', type: 'button' }, '重新扫描');
    var scanInfo = h('span', { class: 'muted small' });
    var scanning = false;
    var tracking = '';
    var autoTried = false;
    var cancelledOnce = false;

    function setScanning(value) {
      scanning = value;
      rescan.disabled = value;
      rescan.textContent = value ? '扫描中…' : '重新扫描';
    }

    function renderInfo(data) {
      if (!data.scanned_at) { scanInfo.textContent = ''; return; }
      var time = new Date(data.scanned_at * 1000);
      scanInfo.textContent = '扫描于 ' + time.toLocaleTimeString('zh-CN', {
        hour: '2-digit', minute: '2-digit'
      }) + ' · ' + fmtNumber(data.files) + ' 个文件';
    }

    function renderGroups(data) {
      state.assets.localPage = data.page;
      renderInfo(data);
      if (!data.groups.length) {
        listHost.replaceChildren(empty('该分类下暂无文件。可切换其他分类，或先在桌面端导出资源。'));
        pagerHost.replaceChildren();
        return;
      }
      var list = h('div', { class: 'list' });
      data.groups.forEach(function (group) {
        var files = h('ul', { class: 'row-files' });
        (group.files || []).slice(0, 12).forEach(function (file) {
          var previewable = /\.(png|jpe?g|gif|webp|bmp|mp4|flv|mkv|ts|mov|webm)$/i.test(file.name || '');
          var node;
          if (previewable) {
            var link = h('a', {
              href: '#', title: '点击预览' + (/^(mp4|flv|mkv|ts|mov|webm)$/i.test((file.name.split('.').pop() || '')) ? '（视频首帧）' : '')
            }, file.name + (file.size ? ' · ' + fmtBytes(file.size) : ''));
            link.addEventListener('click', function (event) {
              event.preventDefault();
              openPreview(data.category, file);
            });
            node = h('li', null, link);
          } else {
            node = h('li', null, file.name + (file.size ? ' · ' + fmtBytes(file.size) : ''));
          }
          files.appendChild(node);
        });
        if ((group.files || []).length > 12) {
          files.appendChild(h('li', null, '…共 ' + group.files.length + ' 个文件'));
        }
        var card = h('div', { class: 'row-card' });
        if (group.cover && group.cover.name) {
          var thumb = h('img', {
            class: 'row-thumb', loading: 'lazy', alt: '',
            title: '点击预览'
          });
          thumb.src = withToken('/api/assets/local/thumb?cat='
            + encodeURIComponent(data.category)
            + '&dir=' + encodeURIComponent(group.cover.dir || '')
            + '&name=' + encodeURIComponent(group.cover.name));
          thumb.addEventListener('click', function () {
            openPreview(data.category, {
              name: group.cover.name, rel_dir: group.cover.dir || ''
            });
          });
          card.appendChild(h('div', { class: 'row-thumb-wrap' }, thumb));
        }
        var main = h('div', { class: 'row-main' },
          h('div', { class: 'row-head' }, h('div', { class: 'row-title' }, group.title || '-')),
          h('div', { class: 'row-meta' },
            h('span', null, group.date || '无日期'),
            h('span', null, '图片 ' + group.n_img),
            h('span', null, '视频 ' + group.n_vid),
            h('span', null, '音频 ' + group.n_aud),
            h('span', null, '文档 ' + group.n_doc),
            h('span', null, fmtBytes(group.size)),
            h('span', null, group.mtime || '')),
          files);
        card.appendChild(main);
        list.appendChild(card);
      });
      listHost.replaceChildren();
      if (data.truncated) {
        listHost.appendChild(h('div', { class: 'muted small', style: 'margin:0 2px 8px' },
          '目录文件超过 50000 个，当前仅展示已扫描部分。'));
      }
      listHost.appendChild(list);
      pager(pagerHost, data.page, data.pages, data.total, function (page) {
        state.assets.localPage = page;
        load();
      });
    }

    function trackScan(jobId) {
      if (!jobId || tracking === jobId) return;
      tracking = jobId;
      setScanning(true);
      jobHost.classList.remove('hidden');
      watchJob(jobHost, jobId, function (job) {
        tracking = '';
        setScanning(false);
        jobHost.classList.add('hidden');
        toast(job.result && job.result.summary ? job.result.summary : '扫描完成', 'success');
        load();
      }, {
        cancelable: true,
        onSettled: function (job) {
          tracking = '';
          setScanning(false);
          if (job.status === 'cancelled') {
            cancelledOnce = true;
            jobHost.replaceChildren();
            jobHost.classList.add('hidden');
            toast('扫描已取消，保留上次结果。', 'info');
            load();
          }
        }
      });
    }

    function startScan(quiet) {
      if (scanning) return;
      setScanning(true);
      if (!quiet) listHost.replaceChildren(h('div', { class: 'loading', text: '正在启动后台扫描…' }));
      post('/api/assets/local/scan', { cat: state.assets.cat }).then(function (data) {
        trackScan(data.job);
      }).catch(function (error) {
        setScanning(false);
        setError(listHost, error, load);
      });
    }

    function load() {
      setLoading(listHost, '正在读取本地文件…');
      api('/api/assets/local/groups?cat=' + encodeURIComponent(state.assets.cat) +
        '&page=' + state.assets.localPage + '&page_size=40')
        .then(function (data) {
          if (data.status === 'idle') {
            renderInfo(data);
            if (!autoTried && !cancelledOnce) {
              autoTried = true;
              startScan();
            } else {
              listHost.replaceChildren(empty('尚未扫描该分类。点右上角「重新扫描」开始。'));
              pagerHost.replaceChildren();
            }
            return;
          }
          renderGroups(data);
          if (data.status === 'scanning' && data.job) trackScan(data.job);
          else if (data.stale && !scanning) startScan(true);
        }).catch(function (error) { setError(listHost, error, load); });
    }

    select.addEventListener('change', function () {
      state.assets.cat = select.value;
      state.assets.localPage = 1;
      tracking = '';
      cancelledOnce = false;
      setScanning(false);
      jobHost.replaceChildren();
      jobHost.classList.add('hidden');
      load();
    });
    rescan.addEventListener('click', function () {
      state.assets.localPage = 1;
      cancelledOnce = false;
      startScan();
    });

    host.appendChild(h('div', { class: 'toolbar' },
      h('span', { class: 'muted small' }, '分类'), select,
      h('span', { style: 'flex:1' }), scanInfo, rescan));
    host.appendChild(jobHost);
    host.appendChild(listHost);
    host.appendChild(pagerHost);
    load();

    function openPreview(category, file) {
      var overlay = h('div', { class: 'preview-overlay' });
      var box = h('div', { class: 'preview-box' });
      var caption = h('div', { class: 'preview-caption' },
        h('span', { class: 'ellipsis' }, file.name),
        h('button', { class: 'btn', type: 'button' }, '关闭'));
      var closeBtn = caption.lastChild;
      var meta = h('div', {
        class: 'muted small', style: 'padding:0 14px 8px'
      }, '正在读取文件信息…');
      var body = h('div', { class: 'preview-body' }, '正在加载预览…');
      box.appendChild(caption);
      box.appendChild(meta);
      box.appendChild(body);
      overlay.appendChild(box);
      document.body.appendChild(overlay);

      function close() {
        overlay.remove();
      }
      closeBtn.addEventListener('click', close);
      overlay.addEventListener('click', function (event) {
        if (event.target === overlay) close();
      });
      document.addEventListener('keydown', function onKey(event) {
        if (event.key === 'Escape') {
          close();
          document.removeEventListener('keydown', onKey);
        }
      });

      api('/api/assets/local/stat?cat=' + encodeURIComponent(category)
        + '&dir=' + encodeURIComponent(file.rel_dir || '')
        + '&name=' + encodeURIComponent(file.name))
        .then(function (info) {
          var kind = info.kind === 'image' ? '图片'
            : (info.kind === 'video' ? '视频（显示首帧）' : '文件');
          meta.textContent = [(info.dir || '根目录'), kind,
            fmtBytes(info.size), info.mtime].join(' · ');
        }).catch(function () {
          meta.textContent = [file.rel_dir || '根目录',
            file.size ? fmtBytes(file.size) : ''].filter(Boolean).join(' · ');
        });

      var url = '/api/assets/local/preview?cat=' + encodeURIComponent(category)
        + '&dir=' + encodeURIComponent(file.rel_dir || '')
        + '&name=' + encodeURIComponent(file.name);
      var image = new Image();
      image.onload = function () {
        body.replaceChildren(image);
      };
      image.onerror = function () {
        api(url).catch(function (error) {
          body.replaceChildren(h('div', { class: 'muted' },
            '预览失败：' + error.message));
        });
        body.replaceChildren(h('div', { class: 'muted' }, '该文件无法预览。'));
      };
      image.src = withToken(url);
    }

  }

  function fmtBytes(value) {
    var size = Number(value || 0);
    if (size < 1024) return size + ' B';
    if (size < 1024 * 1024) return (size / 1024).toFixed(1) + ' KB';
    if (size < 1024 * 1024 * 1024) return (size / 1024 / 1024).toFixed(1) + ' MB';
    return (size / 1024 / 1024 / 1024).toFixed(2) + ' GB';
  }

  function renderOffline(host) {
    host.replaceChildren();
    setLoading(host, '正在读取线下活动清单…');
    api('/api/assets/offline/events').then(function (data) {
      host.replaceChildren();
      if (!data.available) {
        host.appendChild(empty(data.error || '本地快照不可用，请先在「腾讯文档」页同步表格。'));
        return;
      }
      if (!data.events.length) {
        host.appendChild(empty('线下活动表为空；请先在「腾讯文档」页同步表格。'));
        return;
      }
      var offline = state.assets.offline;
      var years = data.years || [];
      if (offline.year && years.indexOf(offline.year) < 0) offline.year = '';
      var yearSel = h('select', { class: 'select' });
      yearSel.appendChild(h('option', { value: '' }, '全部年份'));
      years.forEach(function (year) {
        yearSel.appendChild(h('option', { value: year }, year + ' 年'));
      });
      yearSel.value = offline.year;
      var biliBox = h('input', {
        type: 'checkbox', checked: offline.platforms.has('bilibili')
      });
      var douyinBox = h('input', {
        type: 'checkbox', checked: offline.platforms.has('douyin_archive')
      });
      var searchBtn = h('button', {
        class: 'btn primary', type: 'button', disabled: true
      }, '搜索现场视频');
      var selectionLabel = h('span', { class: 'muted small' }, '未选择活动');
      var toolbar = h('div', { class: 'toolbar' },
        h('span', { class: 'muted small' }, '年份'), yearSel,
        h('label', { class: 'muted small' }, biliBox, ' B站实时'),
        h('label', { class: 'muted small' }, douyinBox, ' 抖音归档'),
        h('span', { style: 'flex:1' }), selectionLabel, searchBtn);
      host.appendChild(toolbar);
      var jobHost = h('div');
      var tableHost = h('div');
      var resultHost = h('div');
      host.appendChild(jobHost);
      host.appendChild(tableHost);
      host.appendChild(resultHost);

      var running = false;

      function visibleRows() {
        var rows = data.events.filter(function (item) {
          return !offline.year || item.year === offline.year;
        });
        if (offline.order) {
          rows = sortRows(rows, [{ key: 'date' }, { key: 'name' }], offline);
        }
        return rows;
      }

      function selectedEvent() {
        if (!offline.selected) return null;
        return data.events.find(function (item) {
          return item.date + '|' + item.name === offline.selected;
        }) || null;
      }

      function updateButtons() {
        var event = selectedEvent();
        selectionLabel.textContent = event
          ? (event.date + ' · ' + event.name)
          : '未选择活动';
        searchBtn.disabled = running || !event || offline.platforms.size === 0;
        searchBtn.textContent = running ? '搜索中…' : '搜索现场视频';
      }

      function updatePlatforms() {
        offline.platforms.clear();
        if (biliBox.checked) offline.platforms.add('bilibili');
        if (douyinBox.checked) offline.platforms.add('douyin_archive');
        updateButtons();
      }
      biliBox.addEventListener('change', updatePlatforms);
      douyinBox.addEventListener('change', updatePlatforms);
      yearSel.addEventListener('change', function () {
        offline.year = yearSel.value;
        offline.selected = null;
        draw();
      });

      function draw() {
        var rows = visibleRows();
        var head = h('tr', null, h('th', { style: 'width:36px' }, ''));
        ['date', 'name'].forEach(function (key) {
          var label = key === 'date' ? '日期' : '活动';
          var mark = offline.order === key
            ? (offline.asc ? ' ↑' : ' ↓') : '';
          head.appendChild(h('th', {
            class: 'sortable',
            onclick: function () {
              cycleSort(offline, key);
              draw();
            }
          }, label + mark));
        });
        ['城市', '场馆', '状态', '已登记'].forEach(function (label) {
          head.appendChild(h('th', null, label));
        });
        var body = h('tbody');
        rows.forEach(function (item) {
          var key = item.date + '|' + item.name;
          var radio = h('input', {
            type: 'radio', name: 'offline-event',
            checked: offline.selected === key
          });
          radio.addEventListener('change', function () {
            offline.selected = key;
            updateButtons();
          });
          body.appendChild(h('tr', null,
            h('td', null, radio),
            h('td', null, item.date || '-'),
            h('td', null, item.name || '-'),
            h('td', null, item.city || '-'),
            h('td', null, item.venue || '-'),
            h('td', null, item.status || '-'),
            h('td', { class: 'num' }, fmtNumber(item.existing || 0))));
        });
        tableHost.replaceChildren(h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' }, h('thead', null, head), body)));
        updateButtons();
      }

      searchBtn.addEventListener('click', function () {
        var event = selectedEvent();
        if (!event || running) return;
        running = true;
        updateButtons();
        post('/api/assets/offline/search', {
          date: event.date, name: event.name,
          platforms: Array.from(offline.platforms)
        }).then(function (data) {
          watchJob(jobHost, data.job, function (job) {
            running = false;
            updateButtons();
            var result = job.result || {};
            var errors = result.errors || [];
            toast((result.summary || '搜索完成')
              + (errors.length ? '（部分请求失败）' : ''), 'success');
            showResult(result);
          }, {
            cancelable: true,
            onSettled: function (job) {
              running = false;
              updateButtons();
              if (job.status === 'cancelled') toast('搜索已取消', 'info');
            }
          });
        }).catch(function (error) {
          running = false;
          updateButtons();
          toast('搜索失败：' + error.message, 'error');
        });
      });

      function showResult(result) {
        var rows = result.results || [];
        var errors = result.errors || [];
        if (!rows.length) {
          resultHost.replaceChildren(h('div', {
            class: 'card', style: 'margin-top:12px'
          },
            h('div', { class: 'row-title' }, '搜索结果'),
            h('div', { class: 'muted small', style: 'margin-top:6px' },
              errors.length
                ? '没有找到结果；部分请求失败：' + errors.join('；')
                : '没有找到达到阈值的现场视频。')));
          return;
        }
        var head = h('tr', null,
          h('th', null, '标题'), h('th', null, '平台'),
          h('th', null, '作者'), h('th', null, '时长'),
          h('th', null, '发布时间'), h('th', { class: 'num' }, '评分'));
        var body = h('tbody');
        rows.forEach(function (item) {
          var title = item.url
            ? h('a', {
                href: item.url, target: '_blank', rel: 'noopener noreferrer'
              }, item.title || '-')
            : (item.title || '-');
          body.appendChild(h('tr', null,
            h('td', { class: 'ellipsis' }, title),
            h('td', null, item.platform || '-'),
            h('td', null, item.author || '-'),
            h('td', null, item.duration || '-'),
            h('td', null, item.publish_time || '-'),
            h('td', { class: 'num' }, item.score || 0)));
        });
        resultHost.replaceChildren(h('div', {
          class: 'card', style: 'margin-top:12px'
        },
          h('div', { class: 'row-title', style: 'margin-bottom:8px' },
            (result.summary || '搜索结果')
            + (errors.length ? '（部分请求失败）' : '')),
          h('div', { class: 'table-wrap' },
            h('table', { class: 'db-table' },
              h('thead', null, head), body))));
      }

      draw();
    }).catch(function (error) {
      setError(host, error, function () { renderOffline(host); });
    });
  }

  function renderTcdoc(root) {
    var generation = ++tcdocRenderGeneration;
    setLoading(root, '正在读取腾讯文档概览…');
    api('/api/tcdoc/overview?doc_key=' + encodeURIComponent(state.tcdoc.docKey))
      .then(function (data) {
        if (!root.isConnected || state.route !== 'tcdoc' || generation !== tcdocRenderGeneration) return;
        state.tcdoc.docKey = data.selected;
        if (!state.tcdoc.tab) state.tcdoc.tab = 'sync';
        var docSelect = h('select', { class: 'select' });
        data.docs.forEach(function (doc) {
          docSelect.appendChild(h('option', { value: doc.key }, doc.name));
        });
        docSelect.value = data.selected || '';
        docSelect.addEventListener('change', function () {
          state.tcdoc.docKey = docSelect.value;
          state.tcdoc.rowsTab = '';
          state.tcdoc.rowsPage = 1;
          state.tcdoc.rowsSort = { order: '', asc: true };
          renderTcdoc(root);
        });
        var current = (data.docs || []).filter(function (doc) {
          return doc.key === data.selected;
        })[0] || {};
        var isTableDoc = current.kind === 'sheet' || current.kind === 'smartsheet';
        var jobHost = h('div');
        var latest = data.latest || {};
        function metricNumber(value) { return value == null ? '-' : fmtNumber(value); }
        var latestText = latest.ts
          ? '最近采集 ' + fmtTime(latest.ts)
            + ' · 浏览量 ' + metricNumber(latest.views)
            + ' · 成员数 ' + metricNumber(latest.members)
            + ' · 已查看人数 ' + metricNumber(latest.readers)
          : '暂无采集记录。';
        var collectBtn = h('button', {
          class: 'btn primary', type: 'button'
        }, '采集指标');
        var syncBtn = h('button', { class: 'btn', type: 'button' }, '同步表格数据');
        syncBtn.hidden = !isTableDoc;
        var openBtn = h('button', { class: 'btn', type: 'button' }, '打开链接');
        openBtn.disabled = !current.url;
        openBtn.addEventListener('click', function () {
          if (current.url) window.open(current.url, '_blank', 'noopener');
        });
        var versionsBtn = h('button', { class: 'btn', type: 'button',
          disabled: !data.selected }, '采集版本');
        var protectionBtn = h('button', { class: 'btn', type: 'button' }, '数据防护…');
        protectionBtn.addEventListener('click', function () {
          window.openTcdocDataProtection({ h: h, api: api, post: post, toast: toast });
        });
        versionsBtn.addEventListener('click', function () {
          state.tcdoc.tab = 'versions';
          tabs.querySelectorAll('.tab').forEach(function (button) { button.classList.remove('active'); });
          renderTab();
        });

        function start(url, label) {
          collectBtn.disabled = true;
          syncBtn.disabled = true;
          post(url, {}).then(function (job) {
            watchJob(jobHost, job.job, function (completedJob) {
              collectBtn.disabled = false;
              syncBtn.disabled = false;
              var result = completedJob.result || {};
              if (url === '/api/tcdoc/sync') {
                var count = result.count, succeeded = result.succeeded;
                var failed = result.failed, partial = result.partial;
                var confirmed = [count, succeeded, failed, partial].every(function (value) {
                  return Number.isSafeInteger(value) && value >= 0;
                }) && count > 0 && succeeded + failed + partial === count;
                if (!confirmed) {
                  toast(label + '结果未确认，请查看任务日志并刷新核对', 'warning');
                } else if (failed === count) {
                  toast(label + '失败：' + failed + '/' + count + ' 篇文档未同步，请查看任务日志', 'error');
                } else if (failed || partial) {
                  toast(label + '未全部完成：成功 ' + succeeded + '，部分 ' + partial
                    + '，失败 ' + failed + ' 篇，请查看任务日志', 'warning');
                } else {
                  toast(label + '已完成：成功 ' + succeeded + '/' + count + ' 篇', 'success');
                }
              } else {
                var versionFailures = result.version_failures || 0;
                toast(versionFailures ? label + '已保存，但有 ' + versionFailures
                  + ' 篇采集版本保存失败，请检查空间后重试' : label + '完成', versionFailures ? 'warning' : 'success');
              }
              renderTcdoc(root);
            }, {
              cancelable: true,
              onSettled: function (job2) {
                collectBtn.disabled = false;
                syncBtn.disabled = false;
                if (job2.status === 'cancelled') toast(label + '已取消', 'info');
              }
            });
          }).catch(function (error) {
            collectBtn.disabled = false;
            syncBtn.disabled = false;
            toast(error.message, 'error');
          });
        }
        collectBtn.addEventListener('click', function () {
          start('/api/tcdoc/collect', '指标采集');
        });
        syncBtn.addEventListener('click', function () {
          start('/api/tcdoc/sync', '表格数据同步');
        });

        var tabs = h('div', { class: 'tabs' });
        var tabHost = h('div');
        var showWriteback = false;
        var stopSheetResize = null;
        var TABS = [
          ['bridge', '中间层同步'], ['sync', isTableDoc ? '表格同步' : '正文预览'],
          ['daily', '指标历史'], ['revision', '修订记录'], ['members', '成员名单'],
          ['docs', '文档管理'],
          ['edit', '修改 / 删除']
        ];
        TABS.forEach(function (item) {
          tabs.appendChild(h('button', {
            class: 'tab' + (state.tcdoc.tab === item[0] ? ' active' : ''),
            type: 'button',
            onclick: function () {
              state.tcdoc.tab = item[0];
              tabs.querySelectorAll('.tab').forEach(function (button, index) {
                button.classList.toggle('active', TABS[index][0] === item[0]);
              });
              renderTab();
            }
          }, item[1]));
        });

        root.replaceChildren(
          h('div', { class: 'card', style: 'margin-bottom:12px' },
            h('div', { class: 'toolbar' },
              h('span', { class: 'muted small' }, '文档'), docSelect,
              openBtn, versionsBtn, protectionBtn, collectBtn, syncBtn,
              h('span', { class: 'spacer' }),
              data.auto ? h('span', { class: 'badge ok' }, '自动维护已开启')
                : h('span', { class: 'badge' }, '自动维护已关闭')),
            h('div', { class: 'muted small', style: 'margin-top:6px' },
              latestText)),
          tabs,
          tabHost,
          jobHost);
        renderTab();

        function renderTab() {
          if (stopSheetResize) stopSheetResize();
          tabHost.replaceChildren();
          if (state.tcdoc.tab === 'versions') {
            window.renderTcdocVersions(tabHost,
              { h: h, api: api, withToken: withToken, cycleSort: cycleSort, sortRows: sortRows,
                columnTools: columnTools },
              { doc_key: data.selected, onLatest: function () {
                state.tcdoc.tab = 'sync';
                showWriteback = false;
                tabs.querySelectorAll('.tab').forEach(function (button, index) {
                  button.classList.toggle('active', TABS[index][0] === 'sync');
                });
                renderTab();
              } });
            return;
          }
          if (state.tcdoc.tab === 'sync') {
            if (isTableDoc) renderSyncTab();
            else renderBodyTab();
          }
          else if (state.tcdoc.tab === 'daily') renderDailyTab();
          else if (state.tcdoc.tab === 'revision') renderMaintenanceTab('revisions', renderRevisionTab);
          else if (state.tcdoc.tab === 'members') renderMaintenanceTab('members', renderMembersTab);
          else if (state.tcdoc.tab === 'docs') renderDocsTab();
          else if (state.tcdoc.tab === 'edit') renderTcdocEdit(tabHost);
          else renderBridgeTab();
        }

        function maintenanceHelpers() {
          return { h: h, api: api, post: post, watchJob: watchJob, toast: toast,
            cycleSort: cycleSort, sortRows: sortRows, columnTools: columnTools, fmtNumber: fmtNumber, fmtTime: fmtTime };
        }

        function renderMaintenanceTab(kind, render) {
          var controls = h('div'), list = h('div');
          tabHost.append(controls, list);
          window.MaintenanceActions.mountFetch(controls, maintenanceHelpers(), {
            kind: kind, docKey: data.selected, docName: current.name,
            onRefreshed: function () { if (list.isConnected) return render(list); return false; }
          });
          render(list);
        }

        function renderBridgeTab() {
          var box = h('div');
          tabHost.appendChild(box);
          var bridgeState = state.tcdoc.bridge;
          var selected = new Set();
          var checkboxMap = {};
          var lastPreview = null;
          var busy = false;
          var refreshInfo = h('div', { class: 'muted small', style: 'margin:6px 0' });
          var gateBadge = h('span', { class: 'badge' }, '读取中…');
          var summary = h('div', { class: 'muted small', style: 'margin:8px 0' });
          var tableHost = h('div');
          var jobHost2 = h('div');
          var tableSel = h('select', { class: 'select grow' });
          var daysSel = h('select', { class: 'select' });
          var accSel = h('select', { class: 'select' },
            h('option', { value: 'default' }, '腾讯表账号'),
            h('option', { value: 'all' }, '全部账号'));
          var dupSel = h('select', { class: 'select' },
            h('option', { value: 'skip' }, '重复：跳过'),
            h('option', { value: 'fill' }, '只读预览：只填空'),
            h('option', { value: 'overwrite' }, '只读预览：覆盖自动字段'));
          var compareBtn = h('button', { class: 'btn', type: 'button' }, '重新比对');
          var refreshBtn = h('button', { class: 'btn', type: 'button' }, '同步前刷新');
          var tsvBtn = h('button', { class: 'btn', type: 'button', disabled: true }, '查看 TSV');
          var uploadBtn = h('button', {
            class: 'btn primary', type: 'button', disabled: true
          }, '上传选中');
          var optBtn = h('button', {
            class: 'btn', type: 'button', disabled: true
          }, '检查新下拉选项');
          var optPanel = h('div');
          var selLabel = h('span', { class: 'muted small' }, '已选 0 条');
          var manualBtn = h('button', {
            class: 'btn', type: 'button', disabled: true
          }, '手动录入');
          var targets = [];
          var maxUpload = 50;
          var targetsRequest = 0;
          var compareRequest = 0;
          var targetsLoading = false;

          function targetNow() {
            var key = tableSel.value;
            return targets.filter(function (item) {
              return item.doc_key + '|' + item.tab_id === key;
            })[0] || null;
          }

          function syncButtons() {
            var target = targetNow();
            var isSnapshot = !!target && target.profile === 'fragments';
            var gate = lastPreview ? lastPreview.refresh.allowed : false;
            var canUpload = !!(target && target.write_mode === 'append');
            selLabel.textContent = '已选 ' + selected.size + ' 条';
            tsvBtn.disabled = !lastPreview || !lastPreview.tsv;
            uploadBtn.disabled = busy || !canUpload || !gate
              || selected.size === 0 || selected.size > maxUpload;
            uploadBtn.textContent = busy ? '处理中…'
              : (canUpload ? '上传选中' : '该表只读');
            optBtn.disabled = busy || !canUpload || selected.size === 0 || selected.size > maxUpload;
            uploadBtn.style.display = isSnapshot ? 'none' : '';
            optBtn.style.display = isSnapshot ? 'none' : '';
            selLabel.style.display = isSnapshot ? 'none' : '';
            compareBtn.textContent = isSnapshot ? '刷新快照' : '重新比对';
            compareBtn.disabled = busy;
            refreshBtn.disabled = busy || !target;
            tableSel.disabled = busy || !targets.length;
          }

          function applyTargetOptions() {
            tableSel.replaceChildren();
            if (!targets.length) {
              tableSel.appendChild(h('option', { value: '' },
                '本地没有已同步的表格（请先「表格同步」）'));
              tableSel.disabled = true;
              bridgeState.docKey = '';
              bridgeState.tabId = '';
              updateTargetUi();
              return;
            }
            tableSel.disabled = false;
            targets.forEach(function (item) {
              tableSel.appendChild(h('option', {
                value: item.doc_key + '|' + item.tab_id
              }, item.doc_name + ' / ' + item.tab_name
                + '（' + item.n_rows + ' 行'
                + (item.write_mode === 'append' ? '' : '，只读') + '）'));
            });
            var wanted = bridgeState.docKey + '|' + bridgeState.tabId;
            if (wanted !== '|' && targets.some(function (item) {
              return item.doc_key + '|' + item.tab_id === wanted;
            })) {
              tableSel.value = wanted;
            }
            updateTargetUi();
          }

          function updateTargetUi() {
            var target = targetNow();
            var isLives = !!target && target.profile === 'lives';
            var isSnapshot = !!target && target.profile === 'fragments';
            accSel.style.display = (isLives || isSnapshot) ? 'none' : '';
            daysSel.disabled = isSnapshot;
            manualBtn.style.display = isSnapshot ? 'none' : '';
            optPanel.replaceChildren();
            dupSel.style.display = isLives ? '' : 'none';
            manualBtn.disabled = busy || !target;
            accSel.value = bridgeState.accounts;
            dupSel.value = bridgeState.dupMode;
            if (target) {
              bridgeState.docKey = target.doc_key;
              bridgeState.tabId = target.tab_id;
            }
            syncButtons();
          }

          function failList(items) {
            if (!items || !items.length) return null;
            return h('div', { class: 'muted small', style: 'margin-top:6px' },
              '未写入 ' + items.length + ' 条：'
              + items.map(function (item) {
                return (item.name || item.title || item.ref || '-')
                  + '（' + (item.reason || item.error || '未知原因') + '）';
              }).join('；'));
          }

          function runCompare() {
            if (targetsLoading) return;
            var target = targetNow();
            if (!target) {
              toast('请先选择表格', 'warning');
              return;
            }
            var request = ++compareRequest;
            busy = true;
            syncButtons();
            setLoading(tableHost, '正在比对本地数据与表格快照…');
            summary.textContent = '';
            post('/api/tcdoc/bridge/preview', {
              doc_key: target.doc_key, tab_id: target.tab_id,
              days: Number(daysSel.value) || 30,
              accounts: accSel.value, dup_mode: dupSel.value
            }).then(function (result) {
              if (request !== compareRequest) return;
              busy = false;
              lastPreview = result;
              selected.clear();
              checkboxMap = {};
              bridgeState.days = result.days;
              bridgeState.dupMode = result.dup_mode || 'skip';
              gateBadge.className = 'badge' + (result.refresh.allowed ? ' ok' : '');
              gateBadge.textContent = result.refresh.allowed
                ? '已刷新，可上传' : '需同步前刷新';
              refreshInfo.textContent = result.refresh.allowed
                ? '刷新门禁通过：' + (result.refresh.message || '')
                : result.refresh.message || '数据未刷新，上传已锁定。';
              var stats = result.stats || {};
              if (result.profile === 'fragments') {
                summary.textContent = '歌曲片段 · 本地快照 '
                  + fmtNumber(result.total) + ' 行（只读）';
                var snapshotSort = { order: '', asc: true };
                var snapshotWidths = result.columns.map(function () { return 1; });
                function drawSnapshot() {
                  var cols = result.columns.map(function (name, i) {
                    return { key: String(i), label: name };
                  });
                  var colgroup = h('colgroup');
                  var totalWidth = snapshotWidths.reduce(function (a, b) { return a + b; }, 0) || 1;
                  var head = h('tr');
                  cols.forEach(function (col, i) {
                    colgroup.appendChild(h('col', { style: 'width:'
                      + (100 * snapshotWidths[i] / totalWidth) + '%' }));
                    head.appendChild(h('th', {
                      class: 'sortable',
                      onclick: function () { cycleSort(snapshotSort, col.key); drawSnapshot(); }
                    }, col.label + (snapshotSort.order === col.key
                      ? (snapshotSort.asc ? ' ↑' : ' ↓') : '')));
                  });
                  var body = h('tbody');
                  sortRows(result.snapshot_rows || [], cols, snapshotSort).forEach(function (cells) {
                    var row = h('tr');
                    cells.forEach(function (value) {
                      row.appendChild(h('td', {
                        title: value, style: 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap'
                      }, value || '-'));
                    });
                    body.appendChild(row);
                  });
                  function fit() {
                    snapshotWidths = result.columns.map(function (name, i) {
                      return Math.min(40, Math.max(name.length, 6,
                        Math.max.apply(null, (result.snapshot_rows || []).map(function (row) {
                          return String(row[i] || '').length;
                        }))));
                    });
                    drawSnapshot();
                  }
                  function reset() {
                    snapshotWidths = result.columns.map(function () { return 1; });
                    drawSnapshot();
                  }
                  head.addEventListener('contextmenu', function (event) {
                    event.preventDefault();
                    var menu = h('div', { class: 'card', style: 'position:fixed;z-index:10000;left:'
                      + event.clientX + 'px;top:' + event.clientY + 'px' },
                      h('button', { class: 'btn mini', onclick: function () { menu.remove(); fit(); } }, '列宽自适应'),
                      h('button', { class: 'btn mini', onclick: function () { menu.remove(); reset(); } }, '重置列宽'));
                    document.body.appendChild(menu);
                    document.addEventListener('click', function () { menu.remove(); }, { once: true });
                  });
                  tableHost.replaceChildren(result.total
                    ? h('div', { class: 'table-wrap' }, h('table', {
                      class: 'db-table', style: 'table-layout:fixed;width:100%'
                    }, colgroup, h('thead', null, head), body))
                    : empty('歌曲片段快照暂无记录，请先在「表格同步」同步该子表。'),
                    h('div', { class: 'toolbar', style: 'margin-top:8px' },
                      h('span', { class: 'muted small', style: 'flex:1' }, result.note || ''),
                      h('button', { class: 'btn mini', onclick: fit }, '自适应'),
                      h('button', { class: 'btn mini', onclick: reset }, '重置')));
                }
                drawSnapshot();
                syncButtons();
                return;
              }
              summary.textContent = '待同步 ' + fmtNumber(result.total)
                + ' 条 · 已同步 ' + fmtNumber(stats.synced_groups)
                + ' · 本地 ' + fmtNumber(stats.local_items)
                + ' 条' + (stats.filtered_partner
                  ? ' · 合作方过滤 ' + fmtNumber(stats.filtered_partner) : '')
                + (stats.with_images ? ' · 含图 ' + fmtNumber(stats.with_images)
                  + ' 条（' + fmtNumber(stats.image_count) + ' 张）' : '')
                + (stats.remote_rows ? ' · 表格 ' + fmtNumber(stats.remote_rows)
                  + ' 行' : '')
                + (stats.since ? ' · 范围自 ' + stats.since : '')
                + (result.existing ? ' · 可追加图片 ' + result.existing + ' 条' : '');
              if (!result.items.length) {
                tableHost.replaceChildren(empty('当前范围没有待同步记录。'));
                syncButtons();
                return;
              }
              var head = h('tr', null,
                h('th', { style: 'width:32px' }, ''),
                h('th', null, '标题'), h('th', null, '时间'),
                h('th', null, '账号'), h('th', null, '平台'),
                h('th', null, '图片'), h('th', null, '标记'));
              var body = h('tbody');
              result.items.forEach(function (item) {
                var check = h('input', {
                  type: 'checkbox', checked: selected.has(item.key)
                });
                checkboxMap[item.key] = check;
                check.addEventListener('change', function () {
                  if (check.checked) selected.add(item.key);
                  else selected.delete(item.key);
                  syncButtons();
                });
                body.appendChild(h('tr', null,
                  h('td', null, check),
                  h('td', { title: item.title }, item.title || '-'),
                  h('td', { class: 'muted small' }, item.time || '-'),
                  h('td', { class: 'muted small' }, item.account || '-'),
                  h('td', { class: 'muted small' }, item.platform || '-'),
                  h('td', { class: 'num' }, item.images ? item.images : ''),
                  h('td', { class: 'muted small' }, item.flag || '')));
              });
              tableHost.replaceChildren(
                h('div', { class: 'table-wrap' },
                  h('table', { class: 'db-table' },
                    h('thead', null, head), body)),
                h('div', { class: 'toolbar', style: 'margin-top:8px' },
                  h('button', {
                    class: 'btn', type: 'button',
                    onclick: function () {
                      selected.clear();
                      result.items.slice(0, maxUpload).forEach(function (item) {
                        selected.add(item.key);
                      });
                      Object.keys(checkboxMap).forEach(function (key) {
                        checkboxMap[key].checked = selected.has(key);
                      });
                      syncButtons();
                    }
                  }, '全选前 ' + maxUpload + ' 条'),
                  h('button', {
                    class: 'btn ghost', type: 'button',
                    onclick: function () {
                      selected.clear();
                      Object.keys(checkboxMap).forEach(function (key) {
                        checkboxMap[key].checked = false;
                      });
                      syncButtons();
                    }
                  }, '清空选择'),
                  result.note ? h('span', { class: 'muted small' },
                    result.note) : null));
              syncButtons();
            }).catch(function (error) {
              if (request !== compareRequest) return;
              busy = false;
              syncButtons();
              setError(tableHost, error, runCompare);
            });
          }

          optBtn.addEventListener('click', function () {
            var target = targetNow();
            if (!target || !selected.size) return;
            optBtn.disabled = true;
            setLoading(optPanel, '正在读取云端字段并比对下拉选项…');
            post('/api/tcdoc/bridge/options', {
              doc_key: target.doc_key, tab_id: target.tab_id,
              days: Number(daysSel.value) || 30,
              accounts: accSel.value, keys: Array.from(selected)
            }).then(function (data) {
              var columns = data.columns || [];
              if (!columns.length) {
                optPanel.replaceChildren(h('div', {
                  class: 'muted small', style: 'margin-top:6px'
                }, '勾选的记录不需要新建下拉选项。'));
                syncButtons();
                return;
              }
              var body = h('tbody');
              columns.forEach(function (item) {
                body.appendChild(h('tr', null,
                  h('td', null, item.column),
                  h('td', null, item.values.join('、'))));
              });
              optPanel.replaceChildren(h('div', {
                class: 'table-wrap', style: 'margin-top:8px'
              }, h('table', { class: 'db-table' },
                h('thead', null, h('tr', null,
                  h('th', null, '下拉列'),
                  h('th', null, '将新建的选项值'))), body),
              h('div', { class: 'muted small', style: 'margin-top:6px' },
                '共 ' + fmtNumber(data.total) + ' 个选项值 · ' + data.note)));
              syncButtons();
            }).catch(function (error) {
              optBtn.disabled = false;
              toast('检查下拉选项失败：' + error.message, 'error');
              optPanel.replaceChildren();
            });
          });

          uploadBtn.addEventListener('click', function () {
            var target = targetNow();
            if (!target || !lastPreview || !selected.size) return;
            if (selected.size > maxUpload) {
              toast('单次最多上传 ' + maxUpload + ' 条', 'warning');
              return;
            }
            var request = { doc_key: target.doc_key, tab_id: target.tab_id,
              days: Number(daysSel.value) || 30, accounts: accSel.value, dup_mode: dupSel.value,
              keys: Array.from(selected) };
            busy = true;
            syncButtons();
            post('/api/tcdoc/bridge/review', request).then(async function (review) {
              if (!uploadBtn.isConnected || !await confirmTcdocReview(review)) return null;
              if (!uploadBtn.isConnected || targetNow().tab_id !== request.tab_id ||
                  targetNow().doc_key !== request.doc_key || JSON.stringify(Array.from(selected)) !== JSON.stringify(request.keys)
                  || (Number(daysSel.value) || 30) !== request.days || accSel.value !== request.accounts || dupSel.value !== request.dup_mode) {
                throw new Error('勾选或范围已变化，请重新校对');
              }
              return post('/api/tcdoc/bridge/upload', Object.assign({}, request, {
                preview_id: review.preview_id, confirmed: true, approved_options: review.new_options
              }));
            }).then(function (data) {
              if (!data) { busy = false; syncButtons(); return; }
              watchJob(jobHost2, data.job, function (job) {
                busy = false;
                var result = job.result || {};
                toast(result.summary || '上传完成',
                  result.verified ? 'success' : 'warning');
                if (jobHost2) {
                  var lines = [
                    h('div', { class: 'muted small' }, result.summary || ''),
                    failList(result.blocked || []),
                    h('div', { class: 'muted small' },
                      '新增 ' + fmtNumber(result.added) + ' 条'
                      + (result.updated ? ' · 追加 ' + result.updated + ' 条' : '')
                      + (result.skipped ? ' · 跳过 ' + result.skipped + ' 条' : '')
                      + (result.missing_images
                        ? ' · 缺图 ' + result.missing_images + ' 张' : ''))
                  ];
                  if ((result.created_options || []).length) {
                    lines.push(h('div', { class: 'muted small' },
                      '新建下拉选项：'
                      + result.created_options.map(function (item) {
                        return item.column + '（' + item.values.join('、') + '）';
                      }).join('；')));
                  }
                  jobHost2.replaceChildren(h('div', {
                    class: 'card', style: 'margin-top:8px'
                  }, lines));
                }
                selected.clear();
                runCompare();
              }, {
                cancelable: true,
                onSettled: function (job) {
                  busy = false;
                  syncButtons();
                  if (job.status === 'error') {
                    toast('上传失败：' + (job.error || '未知错误'), 'error');
                  }
                }
              });
            }).catch(function (error) {
              busy = false;
              syncButtons();
              toast('上传失败：' + error.message, 'error');
            });
          });

          compareBtn.addEventListener('click', reloadTargets);
          tableSel.addEventListener('change', function () {
            compareRequest += 1;
            busy = false;
            lastPreview = null;
            selected.clear();
            checkboxMap = {};
            summary.textContent = '';
            tableHost.replaceChildren();
            updateTargetUi();
          });
          accSel.addEventListener('change', function () {
            bridgeState.accounts = accSel.value;
            runCompare();
          });
          dupSel.addEventListener('change', function () {
            bridgeState.dupMode = dupSel.value;
            runCompare();
          });

          refreshBtn.addEventListener('click', function () {
            var refreshTarget = targetNow();
            if (!refreshTarget) return;
            busy = true;
            syncButtons();
            post('/api/tcdoc/bridge/refresh', {
              doc_key: refreshTarget.doc_key, tab_id: refreshTarget.tab_id
            }).then(function (data) {
              watchJob(jobHost2, data.job, function (job) {
                busy = false;
                toast('同步前刷新完成，可以上传', 'success');
                syncButtons();
                reloadTargets();
              }, {
                onSettled: function (job) {
                  busy = false;
                  syncButtons();
                  if (job.status !== 'done') {
                    toast('刷新未完成：' + (job.error || '请查看任务日志'),
                      'error');
                  }
                }
              });
            }).catch(function (error) {
              busy = false;
              syncButtons();
              toast('刷新失败：' + error.message, 'error');
            });
          });

          manualBtn.addEventListener('click', function () {
            var target = targetNow();
            if (!target || busy) return;
            var identity = { doc_key: target.doc_key, tab_id: target.tab_id };
            manualBtn.disabled = true;
            post('/api/tcdoc/bridge/manual/schema', identity).then(function (schema) {
              var overlay = h('div', { class: 'preview-overlay', tabindex: '-1' });
              var fields = {};
              var panel = h('div');
              var message = h('div', { class: 'muted small', style: 'margin-top:8px;white-space:pre-wrap' });
              var tsv = h('textarea', { class: 'textarea', rows: 5, readonly: true,
                style: 'font-family:monospace;font-size:12px;display:none' });
              var copy = h('button', { class: 'btn', type: 'button' }, '复制 TSV');
              var submit = h('button', { class: 'btn primary', type: 'button' }, '生成 TSV');
              var dirty = false;
              function labelRow(text, input) {
                return h('label', { style: 'display:grid;grid-template-columns:30% minmax(0,1fr);gap:8px;align-items:center;margin-top:8px' },
                  h('span', { class: 'small', style: 'text-align:right;overflow-wrap:anywhere' }, text), input);
              }
              (schema.fields || []).forEach(function (field) {
                var input = h('input', { class: 'input', type: 'text', placeholder: field.name,
                  name: field.internal, style: 'width:100%;min-width:0' });
                input.addEventListener('input', function () { dirty = true; });
                fields[field.internal] = input;
                panel.appendChild(labelRow(field.name, input));
              });
              copy.addEventListener('click', function () { tsv.focus(); tsv.select(); toast('已选中 TSV，请按 Ctrl+C 复制', 'info'); });
              submit.addEventListener('click', function () {
                var values = {};
                Object.keys(fields).forEach(function (key) { values[key] = fields[key].value.trim(); });
                post('/api/tcdoc/bridge/manual/tsv', { doc_key: identity.doc_key, tab_id: identity.tab_id, values: values }).then(function (result) {
                  tsv.value = result.tsv || '';
                  tsv.style.display = copy.style.display = '';
                  message.textContent = '已生成 1 行 TSV，未上传。';
                  dirty = false;
                }).catch(function (error) { message.textContent = '生成 TSV 失败：' + error.message; });
              });
              function close() {
                if (dirty && !window.confirm('放弃本次已填写的内容？')) return;
                overlay.remove();
                manualBtn.disabled = false;
              }
              overlay.addEventListener('click', function (event) { if (event.target === overlay) close(); });
              overlay.appendChild(h('div', { class: 'preview-box', style: 'width:900px;max-width:96vw;max-height:90vh' },
                h('div', { class: 'preview-caption' }, h('span', null, '手动录入 · ' + schema.tab_name), h('button', { class: 'btn mini', type: 'button', onclick: close }, '关闭')),
                h('div', { class: 'preview-body', style: 'padding:12px;max-height:68vh' }, h('div', { class: 'muted small', style: 'margin-bottom:8px' }, '新增待复制行只生成 TSV，不写入腾讯文档。'), panel, message, tsv, copy),
                h('div', { class: 'toolbar', style: 'padding:12px;margin:0' }, h('span', { style: 'flex:1' }), h('button', { class: 'btn', type: 'button', onclick: close }, '取消'), submit)));
              copy.style.display = 'none'; document.body.appendChild(overlay); overlay.focus();
            }).catch(function (error) { manualBtn.disabled = false; toast('读取录入字段失败：' + error.message, 'error'); });
          });

          tsvBtn.addEventListener('click', function () {
            if (!lastPreview || !lastPreview.tsv) return;
            var area = h('textarea', {
              class: 'textarea', rows: '12', readonly: true,
              style: 'width:100%;font-family:monospace;font-size:12px'
            });
            area.value = lastPreview.tsv;
            var overlay = h('div', { class: 'preview-overlay' });
            overlay.addEventListener('click', function (event) {
              if (event.target === overlay) overlay.remove();
            });
            overlay.appendChild(h('div', { class: 'preview-box' },
              h('div', { class: 'preview-caption' },
                h('span', null, (lastPreview.profile === 'fragments' ? '快照 TSV' : '待同步 TSV')
                  + '（全选后 Ctrl+C 复制，不含表头）'),
                h('button', {
                  class: 'btn mini', type: 'button',
                  onclick: function () { overlay.remove(); }
                }, '关闭')),
              h('div', { class: 'preview-body' }, area)));
            document.body.appendChild(overlay);
            area.focus();
            area.select();
          });

          box.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px' },
            h('div', { class: 'toolbar' },
              h('span', { class: 'muted small' }, '表格'), tableSel,
              h('span', { class: 'muted small' }, '时间'), daysSel,
              accSel, dupSel, compareBtn),
            h('div', { class: 'toolbar', style: 'margin-top:8px' },
              refreshBtn, gateBadge, tsvBtn, optBtn, uploadBtn, manualBtn,
              h('span', { style: 'flex:1' }), selLabel),
            optPanel,
            refreshInfo,
            h('div', { class: 'muted small', style: 'margin-top:4px' },
              '比对只读本地快照与本地采集数据；批量上传只限「官方动态」「直播记录」且仅新增，'
              + '需先「同步前刷新」（或桌面端跳过同步前刷新），单次最多 50 条。')));
          box.appendChild(summary);
          box.appendChild(tableHost);
          box.appendChild(jobHost2);

          function reloadTargets() {
            var request = ++targetsRequest;
            compareRequest += 1;
            targetsLoading = true;
            busy = true;
            lastPreview = null;
            selected.clear();
            checkboxMap = {};
            summary.textContent = '';
            tableSel.disabled = true;
            manualBtn.disabled = true;
            syncButtons();
            setLoading(tableHost, '正在读取目标表格…');
            api('/api/tcdoc/bridge').then(function (data) {
              if (request !== targetsRequest) return;
              targetsLoading = false;
              busy = false;
              targets = data.targets || [];
              maxUpload = data.max_upload || 50;
              daysSel.replaceChildren();
              (data.days || []).forEach(function (item) {
                daysSel.appendChild(h('option', {
                  value: item.value, selected: item.value === bridgeState.days
                }, item.label));
              });
              if (!daysSel.value) daysSel.value = String(bridgeState.days);
              gateBadge.className = 'badge' + (data.refresh.allowed ? ' ok' : '');
              gateBadge.textContent = data.refresh.allowed
                ? '已刷新，可上传' : '需同步前刷新';
              refreshInfo.textContent = (data.refresh.allowed
                ? '刷新门禁通过：' : '') + (data.refresh.message || '')
                + (data.bypass ? '（桌面端已开启跳过同步前刷新）' : '');
              applyTargetOptions();
              if (targets.length) runCompare();
              else {
                tableHost.replaceChildren(empty(
                  '当前范围没有可用表格，可调整子表范围或先同步表格。'));
              }
            }).catch(function (error) {
              if (request !== targetsRequest) return;
              targetsLoading = false;
              busy = false;
              tableSel.disabled = !targets.length;
              updateTargetUi();
              setError(tableHost, error, reloadTargets);
            });
          }
          reloadTargets();
        }

        function renderBodyTab() {
          var docKey = state.tcdoc.docKey;
          var pages = [];
          var cacheStamp = '';
          var bodyLayouts = new Map();
          var bodyAnchors = new Map();
          var bodyRequest = 0;
          var busy = false;
          var pageSelect = h('select', { class: 'select grow', 'aria-label': '正文页面' });
          var exportText = h('button', { class: 'btn', type: 'button', disabled: true,
            title: '导出当前预览的文字；图片保留在本地存档中' }, '导出文字');
          var fetchBody = h('button', { class: 'btn primary', type: 'button' }, '抓取正文');
          var note = h('div', { class: 'muted small', style: 'margin:8px 0' });
          var content = h('div', { class: 'card', style: 'max-height:65vh;overflow:auto' });
          var toolbar = h('div', { class: 'toolbar' },
            h('span', { class: 'muted small' }, '页面'), pageSelect,
            h('span', { class: 'spacer' }), exportText, fetchBody);
          tabHost.appendChild(toolbar);
          tabHost.appendChild(note);
          tabHost.appendChild(content);

          function currentPages() {
            if (pageSelect.value === 'all') return pages;
            return pages.filter(function (item) { return item.id === pageSelect.value; });
          }

          function imageUrl(pageId, imageKey) {
            return withToken('/api/tcdoc/body/image?doc_key=' + encodeURIComponent(docKey)
              + '&page_id=' + encodeURIComponent(pageId)
              + '&image_key=' + encodeURIComponent(imageKey)
              + '&expected_stamp=' + encodeURIComponent(cacheStamp));
          }

          // The owner supplies a bounded portable fragment, never remote HTML.
          // Parse as inert XML, validate it in full, then build fresh HTML nodes.
          function parseBodyLayout(page) {
            var fragment = page.html;
            if (!fragment) return null;
            function reject() { throw new Error('body layout rejected'); }
            function safeText(value) {
              for (var character of value) {
                var code = character.codePointAt(0);
                if (code < 32 && code !== 9 && code !== 10 && code !== 13
                    || code === 127 || code >= 0xd800 && code <= 0xdfff) return false;
              }
              return true;
            }
            function externalLink(value) {
              if (!value || value.length > 4096 || value.indexOf(String.fromCharCode(92)) >= 0
                  || Array.from(value).some(function (character) { return character.codePointAt(0) <= 32; })) return false;
              var parsed;
              try { parsed = new URL(value); } catch (error) { return false; }
              if (!/^https?:$/.test(parsed.protocol) || !/^[A-Za-z0-9.-]+$/.test(parsed.hostname)
                  || parsed.username || parsed.password || parsed.port) return false;
              var fields = Array.from(parsed.searchParams);
              var sensitive = /cookie|token|ticket|secret|auth|session|signature|credential|password|passwd|xsrf|csrf|bearer|jwt|(?:^|[_-])(?:code|key|sig|skey|sid|uin)(?:$|[_-])/i;
              if (fields.length > 32 || fields.some(function (entry) {
                return !/^(tab|page|lang|hl|v|p|t|bvid|aid)$/.test(entry[0])
                  || sensitive.test(entry[0]) || sensitive.test(entry[1]) || entry[1].length > 256;
              })) return false;
              return !parsed.hash || /^[A-Za-z][A-Za-z0-9_.:-]{0,127}$/.test(parsed.hash.slice(1))
                && !sensitive.test(parsed.hash.slice(1));
            }
            function validStyle(name, value) {
              if (/^(color|background-color|border-color)$/.test(name)) return /^(#[0-9a-f]{3}(?:[0-9a-f]{3})?|transparent)$/.test(value);
              if (name === 'font-size') return /^([0-9]{1,2}(?:\.[0-9]{1,2})?)px$/.test(value) && parseFloat(value) >= 8 && parseFloat(value) <= 72;
              if (name === 'text-align') return /^(left|center|right|justify)$/.test(value);
              if (name === 'vertical-align') return /^(top|middle|bottom)$/.test(value);
              if (name === 'font-weight') return /^(normal|bold)$/.test(value);
              if (name === 'font-style') return /^(normal|italic)$/.test(value);
              if (name === 'text-decoration') return /^(none|underline|line-through)$/.test(value);
              if (name === 'white-space') return /^(normal|pre|pre-wrap)$/.test(value);
              if (name === 'border-collapse') return value === 'collapse';
              if (/^(padding|padding-left|margin|margin-left|text-indent)$/.test(name)) return /^(?:[0-9]|[1-4][0-9]|50)px$/.test(value);
              if (name === 'border') return /^(0|1px solid #[0-9a-f]{6})$/.test(value);
              return name === 'width' && /^(?:[1-9][0-9]?|100)%$/.test(value);
            }
            try {
              if (typeof fragment !== 'string' || fragment.length > 1024 * 1024
                  || !safeText(fragment) || new TextEncoder().encode(fragment).length > 1024 * 1024
                  || /<!|<\?|\/>/.test(fragment)) reject();
              var xml = new DOMParser().parseFromString('<portable>' + fragment.replace(
                /<(br|img|hr)(\s[^<>]*?)?>/g, '<$1$2/>') + '</portable>', 'application/xml');
              if (xml.getElementsByTagName('parsererror').length || xml.documentElement.tagName !== 'portable') reject();
              var ids = new Set();
              var count = 0;
              var localLinks = [];
              function validate(node, depth, inLink) {
                if (++count > 100000 || depth > 192) reject();
                if (node.nodeType === Node.TEXT_NODE) {
                  if (!safeText(node.nodeValue)) reject();
                  return;
                }
                var tag = node.tagName;
                if (node.nodeType !== Node.ELEMENT_NODE || node.namespaceURI
                    || !/^(p|div|span|br|strong|em|u|s|code|pre|h[1-6]|blockquote|ul|ol|li|table|tbody|tr|td|th|a|img|hr)$/.test(tag)
                    || tag === 'a' && inLink) reject();
                Array.from(node.attributes).forEach(function (attr) {
                  var name = attr.name, value = attr.value;
                  if (!safeText(value) || attr.namespaceURI) reject();
                  if (name === 'id') {
                    if (!/^block-[A-Za-z0-9_-]{1,256}$/.test(value) || ids.has(value)) reject();
                    ids.add(value);
                  } else if (name === 'style') {
                    var seen = new Set();
                    value.split(';').forEach(function (entry) {
                      var pair = entry.split(':');
                      if (pair.length !== 2 || seen.has(pair[0]) || !validStyle(pair[0], pair[1])) reject();
                      seen.add(pair[0]);
                    });
                  } else if (tag === 'img' && name === 'src') {
                    if (!/^tcdoc-body-image:\/[0-9]{1,6}$/.test(value) || Number(value.split('/')[1]) >= (page.images || []).length) reject();
                  } else if (tag === 'img' && name === 'alt') {
                    if (value.length > 2048) reject();
                  } else if (tag === 'img' && /^(width|height)$/.test(name)) {
                    if (!(name === 'width' && /^(?:[1-9][0-9]?|100)%$/.test(value))
                        && (!/^[1-9][0-9]{0,4}$/.test(value) || Number(value) > 32768)) reject();
                  } else if (tag === 'img' && name === 'data-fit') {
                    if (!/^(cover|contain)$/.test(value)) reject();
                  } else if (tag === 'img' && name === 'data-position') {
                    if (!/^(?:[0-9]|[1-9][0-9]|100)$/.test(value)) reject();
                  } else if (tag === 'a' && name === 'href') {
                    var target = /^tcdoc-page:\/([A-Za-z0-9_-]{1,256})(?:#(block-[A-Za-z0-9_-]{1,256}))?$/.exec(value);
                    if (target) localLinks.push(target);
                    else if (!externalLink(value)) reject();
                  } else if ((tag === 'td' || tag === 'table') && name === 'width') {
                    if (!validStyle('width', value)) reject();
                  } else if (tag === 'ol' && name === 'start') {
                    if (!/^[1-9][0-9]{0,5}$/.test(value)) reject();
                  } else if (tag === 'table' && /^(cellpadding|cellspacing|border)$/.test(name)) {
                    if (!/^(?:[0-9]|1[0-2])$/.test(value)) reject();
                  } else reject();
                });
                if (tag === 'a' && !node.hasAttribute('href') || tag === 'img' && !node.hasAttribute('src')
                    || /^(br|img|hr)$/.test(tag) && node.childNodes.length) reject();
                Array.from(node.childNodes).forEach(function (child) { validate(child, depth + 1, inLink || tag === 'a'); });
              }
              Array.from(xml.documentElement.childNodes).forEach(function (node) { validate(node, 1, false); });
              localLinks.forEach(function (link) { if (link[1] === page.id && link[2] && !ids.has(link[2])) reject(); });
              return { root: xml.documentElement, ids: ids };
            } catch (error) { return { rejected: true }; }
          }

          function bodyImage(page, index, layout, inLink) {
            var item = (page.images || [])[index];
            var label = layout && layout.getAttribute('alt') || item.name || ('图片 ' + (index + 1));
            if (item.status !== 'downloaded') return h('span', { class: 'error' },
              label + '：' + (item.error || '图片下载失败，请重新抓取后重试'));
            var url = imageUrl(page.id, item.key);
            var picture = h('img', { src: url, alt: label, loading: 'lazy', decoding: 'async',
              referrerpolicy: 'no-referrer', style: 'max-width:100%;height:auto;vertical-align:middle' });
            if (layout) {
              if (layout.hasAttribute('width')) picture.style.width = layout.getAttribute('width').replace(/^([0-9]+)$/, '$1px');
              if (layout.getAttribute('data-fit') === 'cover') {
                picture.style.objectFit = 'cover';
                picture.style.objectPosition = '50% ' + (layout.getAttribute('data-position') || '50') + '%';
                if (layout.hasAttribute('height')) picture.style.height = layout.getAttribute('height') + 'px';
              }
            }
            var original = inLink ? picture : h('a', { href: url, target: '_blank',
              rel: 'noopener noreferrer', referrerpolicy: 'no-referrer', title: '打开原图' }, picture);
            picture.addEventListener('error', function () {
              original.replaceWith(h('span', { class: 'error' },
                label + '：本地图片不可用或存档已更新，请刷新文档后重试。'));
            });
            if (layout && item.error) return h('span', null, original, h('span', { class: 'muted small' },
              '本次图片更新失败，已保留上次图片：' + item.error));
            return original;
          }

          function bodyLayout(page, parsed, used) {
            var missing = false;
            function copy(node, inLink) {
              if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.nodeValue);
              var tag = node.tagName;
              if (tag === 'img') {
                var index = Number(node.getAttribute('src').split('/')[1]);
                used.add(index);
                return bodyImage(page, index, node, inLink);
              }
              var target = tag === 'a' && /^tcdoc-page:\/([^#]+)(?:#(.+))?$/.exec(node.getAttribute('href'));
              var selected = target && bodyLayouts.get(target[1]);
              var validTarget = target && bodyLayouts.has(target[1])
                && (!target[2] || selected && selected.ids && selected.ids.has(target[2]));
              var element = h(tag === 'a' && target && !validTarget ? 'span' : tag);
              Array.from(node.attributes).forEach(function (attr) {
                if (attr.name === 'id') bodyAnchors.set(page.id + '#' + attr.value, element);
                else if (attr.name !== 'href') element.setAttribute(attr.name, attr.value);
              });
              if (tag === 'a') {
                if (target) {
                  if (validTarget) {
                    element.href = '#';
                    element.addEventListener('click', function (event) {
                      event.preventDefault();
                      if (pageSelect.value !== 'all' && pageSelect.value !== target[1]) {
                        pageSelect.value = target[1]; draw();
                      }
                      var anchor = bodyAnchors.get(target[1] + (target[2] ? '#' + target[2] : ''));
                      if (anchor) anchor.scrollIntoView({ block: 'start' });
                    });
                  } else missing = true;
                } else {
                  element.href = node.getAttribute('href'); element.target = '_blank';
                  element.rel = 'noopener noreferrer'; element.referrerPolicy = 'no-referrer';
                }
                if (!element.style.color) element.style.color = '#285ebc';
              }
              if (tag === 'pre') { element.style.maxWidth = '100%'; element.style.overflow = 'auto'; }
              if (tag === 'code') { element.style.background = 'transparent'; element.style.color = 'inherit'; }
              if ((tag === 'tr' || tag === 'th') && !element.style.backgroundColor) element.style.backgroundColor = 'transparent';
              if (tag === 'th') { element.style.color = 'inherit'; element.style.fontSize = 'inherit'; }
              if (tag === 'table') {
                element.style.tableLayout = 'fixed'; element.style.maxWidth = '100%';
                element.style.minWidth = '0'; element.style.color = 'inherit';
              }
              Array.from(node.childNodes).forEach(function (child) {
                element.appendChild(copy(child, inLink || tag === 'a' && (!target || validTarget)));
              });
              return element;
            }
            // Document paper keeps the original default ink and card colors in
            // both UI themes, as does the desktop document preview.
            var result = h('div', { style: 'overflow-wrap:anywhere;color:#263449;background:#fff;padding:12px' });
            Array.from(parsed.root.childNodes).forEach(function (node) { result.appendChild(copy(node, false)); });
            if (missing) result.appendChild(h('p', { class: 'small' },
              '部分引用目标不在本次存档，已保留文字并停用跳转。'));
            return result;
          }

          function draw() {
            content.replaceChildren();
            bodyAnchors.clear();
            var visible = currentPages();
            if (!visible.length) {
              content.appendChild(empty('本地暂无正文存档，点「抓取正文」保存文字与图片。'));
              return;
            }
            visible.forEach(function (page) {
              var section = h('section', { style: 'margin-bottom:16px' });
              var parsed = bodyLayouts.get(page.id);
              var rich = parsed && !parsed.rejected;
              var used = new Set();
              bodyAnchors.set(page.id, section);
              if (pages.length > 1 && !(rich && parsed.root.querySelector('h1'))) section.appendChild(h('div', {
                class: 'row-title', style: 'margin-bottom:8px'
              }, page.title || '未命名页面'));
              if (page.error) section.appendChild(h('div', { class: 'error' }, page.error));
              if (rich) section.appendChild(bodyLayout(page, parsed, used));
              else if (page.text || !(page.images || []).length) {
                section.appendChild(h('div', {
                  style: 'white-space:pre-wrap;overflow-wrap:anywhere'
                }, page.text || '（空白页）'));
              }
              if (parsed && parsed.rejected) section.appendChild(h('p', { class: 'muted small' },
                '本页排版未通过本地校验，已显示文字与图片。'));
              if (!page.images_captured) section.appendChild(h('div', {
                class: 'muted small', style: 'margin-top:8px'
              }, '旧存档仅含文字，点「重新抓取」补齐正文图片。'));
              (page.images || []).forEach(function (item, index) {
                if (used.has(index)) return;
                var label = item.name || ('图片 ' + (index + 1));
                var figure = h('figure', { style: 'margin:12px 0' });
                if (item.status === 'downloaded') {
                  figure.appendChild(bodyImage(page, index, null, false));
                  if (item.error) figure.appendChild(h('div', {
                    class: 'muted small', style: 'margin-top:4px'
                  }, '本次图片更新失败，已保留上次图片：' + item.error));
                } else {
                  figure.appendChild(h('div', { class: 'error' },
                    label + '：' + (item.error || '图片下载失败，请重新抓取后重试')));
                }
                figure.appendChild(h('figcaption', {
                  class: 'muted small', style: 'margin-top:4px;overflow-wrap:anywhere'
                }, label));
                section.appendChild(figure);
              });
              content.appendChild(section);
            });
            content.scrollTop = 0;
          }

          function applyBody(result) {
            if (state.tcdoc.docKey !== docKey || !toolbar.isConnected) return;
            cacheStamp = result.cache_stamp || '';
            pages = result.pages || [];
            bodyLayouts.clear();
            pages.forEach(function (page) { bodyLayouts.set(page.id, parseBodyLayout(page)); });
            var selected = pageSelect.value;
            pageSelect.replaceChildren(h('option', { value: 'all' },
              '全部（' + pages.length + ' 篇）'));
            pages.forEach(function (page) {
              var level = Number.isInteger(page.level) && page.level >= 0 && page.level <= 32 ? page.level : 0;
              pageSelect.appendChild(h('option', { value: page.id }, '　'.repeat(level) + (page.title || '未命名页面')));
            });
            if (pages.some(function (page) { return page.id === selected; })) pageSelect.value = selected;
            pageSelect.disabled = pages.length < 2;
            exportText.disabled = !pages.length || busy;
            fetchBody.textContent = pages.length ? '重新抓取' : '抓取正文';
            var images = result.images || {};
            var capture = result.capture || {};
            note.textContent = (result.last ? '本地存档于 ' + result.last + ' · ' : '')
              + '共 ' + pages.length + ' 篇 · 图片 ' + (images.downloaded || 0)
              + ' / ' + (images.total || 0) + ' 张'
              + (images.failed ? ' · ' + images.failed + ' 张失败，可重新抓取重试' : '')
              + (capture.skipped ? ' · ' + capture.skipped + ' 篇抓取失败，已保留旧存档' : '')
              + (capture.complete === false ? ' · 页面列表未完整读取，缺失页面旧存档保留' : '')
              + (capture.snapshot_failed ? ' · Markdown 快照写入失败，正文已存入数据库' : '')
              + (capture.version_failed ? ' · 采集版本保存失败，请检查磁盘空间后重新抓取' : '');
            draw();
          }

          function loadBody() {
            var request = ++bodyRequest;
            setLoading(content, '正在读取本地正文与图片…');
            api('/api/tcdoc/body?doc_key=' + encodeURIComponent(docKey))
              .then(function (result) {
                if (request === bodyRequest) applyBody(result);
              }).catch(function (error) {
                if (request === bodyRequest && state.tcdoc.docKey === docKey && toolbar.isConnected) {
                  setError(content, error, loadBody);
                }
              });
          }

          pageSelect.addEventListener('change', draw);
          exportText.addEventListener('click', function () {
            var visible = currentPages();
            if (!visible.length) return;
            var text = visible.map(function (page) {
              return '# ' + (page.title || current.name || '文档') + '\n\n' + page.text;
            }).join('\n\n');
            var blobUrl = URL.createObjectURL(new Blob(['\ufeff' + text], {
              type: 'text/markdown;charset=utf-8'
            }));
            var link = h('a', { href: blobUrl,
              download: (current.name || '正文').replace(/[<>:"/\\|?*]/g, '_') + '.md' });
            document.body.appendChild(link);
            link.click();
            link.remove();
            setTimeout(function () { URL.revokeObjectURL(blobUrl); }, 2000);
          });
          fetchBody.addEventListener('click', function () {
            if (busy) return;
            var request = ++bodyRequest;
            busy = true;
            fetchBody.disabled = true;
            exportText.disabled = true;
            fetchBody.textContent = '抓取中…';
            post('/api/tcdoc/body/fetch', { doc_key: docKey }).then(function (result) {
              if (request !== bodyRequest || state.tcdoc.docKey !== docKey || !toolbar.isConnected) return;
              watchJob(jobHost, result.job, function (job) {
                if (request !== bodyRequest || state.tcdoc.docKey !== docKey || !toolbar.isConnected) return;
                busy = false;
                applyBody(job.result || {});
              }, { cancelable: true, onSettled: function (job) {
                if (request !== bodyRequest || state.tcdoc.docKey !== docKey || !toolbar.isConnected) return;
                busy = false;
                fetchBody.disabled = false;
                exportText.disabled = !pages.length;
                fetchBody.textContent = pages.length ? '重新抓取' : '抓取正文';
                if (job.status === 'cancelled') {
                  note.textContent = '已取消，已下载的图片保留；可重新抓取继续。';
                } else if (job.status === 'error') {
                  note.textContent = '本轮抓取失败，继续显示原存档：' + (job.error || '请稍后重试');
                }
              } });
            }).catch(function (error) {
              if (request !== bodyRequest || state.tcdoc.docKey !== docKey || !toolbar.isConnected) return;
              busy = false;
              fetchBody.disabled = false;
              exportText.disabled = !pages.length;
              fetchBody.textContent = pages.length ? '重新抓取' : '抓取正文';
              note.textContent = '本轮抓取失败，继续显示原存档：' + error.message;
            });
          });
          loadBody();
        }

        function sortableHeader(label, key, order, redraw) {
          var active = order.order === key;
          function sort() { cycleSort(order, key); redraw(); }
          return h('th', { class: 'sortable', tabIndex: 0,
            'aria-sort': active ? (order.asc ? 'ascending' : 'descending') : 'none',
            title: label + '：点击切换升序、降序和默认顺序',
            onclick: sort, onkeydown: function (event) {
              if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault(); sort();
              }
            }
          }, label + (active ? (order.asc ? ' ↑' : ' ↓') : ''));
        }

        function renderSyncTab() {
          var toolbar = h('div', { class: 'toolbar tcdoc-sheet-bar' });
          tabHost.appendChild(toolbar);
          if (data.is_writeback_doc === true) {
            var views = h('div', { class: 'tcdoc-sheet-views', role: 'group', 'aria-label': '表格同步视图' });
            ['本地快照', '云端回写'].forEach(function (title, index) {
              var cloud = index === 1;
              views.appendChild(h('button', { type: 'button', 'aria-pressed': String(showWriteback === cloud),
                onclick: function () {
                  if (cloud === showWriteback) return;
                  showWriteback = cloud;
                  renderTab();
                  tabHost.querySelector('.tcdoc-sheet-views [aria-pressed="true"]').focus();
                } }, title));
            });
            toolbar.appendChild(views);
            if (showWriteback) {
              renderWritebackTab(toolbar);
              return;
            }
          }
          var sheets = data.tables.sheets || [];
          var docKey = data.selected;
          var cacheStamp = (data.tables || {}).cache_stamp || '';
          var rowsRequest = 0;
          var rowsPageSize = 0;
          var changesOverlay = null;
          var widths = [];
          var sheetSelect = h('select', { class: 'select' });
          if (!sheets.length) {
            sheetSelect.appendChild(h('option', { value: '' }, '（暂无子表）'));
            sheetSelect.disabled = true;
          }
          sheets.forEach(function (sheet) {
            sheetSelect.appendChild(h('option', {
              value: sheet.tab_id,
              selected: state.tcdoc.rowsTab === sheet.tab_id
            }, (sheet.tab_name || sheet.tab_id) + (sheet.skipped ? '（未采集）' : '')));
          });
          if (!sheets.some(function (sheet) { return sheet.tab_id === state.tcdoc.rowsTab; })) {
            state.tcdoc.rowsTab = '';
            state.tcdoc.rowsPage = 1;
            state.tcdoc.rowsSort = { order: '', asc: true };
          }
          if (!state.tcdoc.rowsTab && sheets.length) {
            var firstSheet = sheets.find(function (sheet) { return !sheet.skipped; }) || sheets[0];
            state.tcdoc.rowsTab = firstSheet.tab_id;
            sheetSelect.value = firstSheet.tab_id;
          }
          var newest = h('input', { type: 'checkbox', checked: state.tcdoc.rowsNewest });
          var changesBtn = h('button', { class: 'btn', type: 'button',
            disabled: !docKey }, '最近变更');
          var rowsHost = h('div');
          var pagerHost = h('div', { class: 'col-pager' });
          toolbar.append(
            h('span', { class: 'muted small' }, '工作表'), sheetSelect,
            h('label', { class: 'check' }, newest, ' 最新在前'),
            h('span', { class: 'spacer' }), changesBtn);
          tabHost.appendChild(rowsHost);
          tabHost.appendChild(pagerHost);
          sheetSelect.addEventListener('change', function () {
            state.tcdoc.rowsTab = sheetSelect.value;
            state.tcdoc.rowsPage = 1;
            state.tcdoc.rowsSort = { order: '', asc: true };
            widths = [];
            loadRows();
          });
          newest.addEventListener('change', function () {
            state.tcdoc.rowsNewest = newest.checked;
            state.tcdoc.rowsPage = 1;
            state.tcdoc.rowsSort = { order: '', asc: true };
            loadRows();
          });
          changesBtn.addEventListener('click', openChanges);
          var resizeFrame = null;
          function visiblePageSize() {
            // Leave room for the sheet summary, header, column tools and pager.
            var room = window.innerHeight - Math.max(0, rowsHost.getBoundingClientRect().top) - 160;
            return Math.max(1, Math.min(200, Math.floor(room / 38)));
          }
          function rowsResized() {
            if (!rowsHost.isConnected) {
              window.removeEventListener('resize', rowsResized);
              return;
            }
            if (resizeFrame !== null) cancelAnimationFrame(resizeFrame);
            resizeFrame = requestAnimationFrame(function () {
              resizeFrame = null;
              if (rowsHost.isConnected && visiblePageSize() !== rowsPageSize) loadRows();
            });
          }
          window.addEventListener('resize', rowsResized);
          stopSheetResize = function () {
            window.removeEventListener('resize', rowsResized);
            if (resizeFrame !== null) cancelAnimationFrame(resizeFrame);
            stopSheetResize = null;
          };

          function openChanges() {
            if (changesOverlay && changesOverlay.isConnected) {
              changesOverlay.querySelector('button').focus();
              return;
            }
            var previousFocus = document.activeElement;
            var overlay = h('div', { class: 'preview-overlay', role: 'dialog',
              'aria-modal': 'false', 'aria-label': '最近变更',
              style: 'background:transparent;pointer-events:none' });
            changesOverlay = overlay;
            var box = h('div', { class: 'preview-box',
              style: 'width:1040px;max-width:100%;min-width:0;pointer-events:auto' });
            var description = h('div', { class: 'muted small' });
            var changeHost = h('div');
            var note = h('span', { class: 'muted small', style: 'flex:1' });
            var widthHost = h('span', { class: 'toolbar', style: 'margin:0' });
            var refreshBtn = h('button', { class: 'btn', type: 'button' }, '刷新');
            var closeBtn = h('button', { class: 'btn', type: 'button' }, '关闭');
            var changeSort = { order: '', asc: true };
            var changeWidths = [];
            var changesRequest = 0;
            function close() {
              changesRequest += 1;
              overlay.remove();
              if (changesOverlay === overlay) changesOverlay = null;
              if (previousFocus && previousFocus.isConnected) previousFocus.focus();
            }
            closeBtn.addEventListener('click', close);
            refreshBtn.addEventListener('click', loadChanges);
            overlay.addEventListener('keydown', function (event) {
              if (event.key === 'Escape') { event.preventDefault(); close(); }
            });
            box.appendChild(h('div', { class: 'preview-caption' },
              h('span', null, '最近变更 · ' + (current.name || docKey))));
            box.appendChild(h('div', { style: 'padding:12px;overflow:auto;min-height:0;display:grid;gap:12px' },
              description, changeHost));
            box.appendChild(h('div', { class: 'toolbar', style: 'padding:12px;margin:0;border-top:1px solid var(--border)' },
              refreshBtn, note, widthHost, closeBtn));
            overlay.appendChild(box);
            tabHost.appendChild(overlay);
            closeBtn.focus();
            loadChanges();

            function loadChanges() {
              var request = ++changesRequest;
              refreshBtn.disabled = true;
              widthHost.replaceChildren();
              note.textContent = '';
              setLoading(changeHost, '正在读取本地变更记录…');
              api('/api/tcdoc/recent-changes?doc_key=' + encodeURIComponent(docKey) + '&limit=60')
                .then(function (result) {
                  if (!overlay.isConnected || request !== changesRequest) return;
                  refreshBtn.disabled = false;
                  description.textContent = result.description;
                  note.textContent = '最近 ' + fmtNumber(result.total) + ' 条';
                  var columns = [
                    { key: 'ts', label: '检测时间' }, { key: 'tab_name', label: '工作表' },
                    { key: 'kind', label: '变更' }, { key: 'record_id', label: '记录' },
                    { key: 'summary', label: '内容' }
                  ];
                  function drawChanges() {
                    widthHost.replaceChildren();
                    if (!result.rows.length) {
                      changeHost.replaceChildren(empty('还没有本地同步变更记录，完成表格同步后可在此查看。'));
                      return;
                    }
                    var head = h('tr');
                    columns.forEach(function (column) {
                      head.appendChild(sortableHeader(column.label, column.key, changeSort, drawChanges));
                    });
                    var body = h('tbody');
                    sortRows(result.rows, columns, changeSort).forEach(function (row) {
                      var tr = h('tr');
                      columns.forEach(function (column) {
                        var value = row[column.key] == null ? '' : String(row[column.key]);
                        tr.appendChild(h('td', { title: value,
                          style: 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap' }, value || '-'));
                      });
                      body.appendChild(tr);
                    });
                    var table = h('table', { class: 'db-table',
                      style: 'width:100%;min-width:0;table-layout:fixed' }, h('thead', null, head), body);
                    changeHost.replaceChildren(h('div', { class: 'table-wrap' }, table));
                    columnTools(table, widthHost, columns, result.rows, changeWidths, { menuHost: overlay });
                  }
                  drawChanges();
                }).catch(function (error) {
                  if (!overlay.isConnected || request !== changesRequest) return;
                  refreshBtn.disabled = false;
                  setError(changeHost, error, loadChanges);
                });
            }
          }

          function loadRows() {
            var request = ++rowsRequest;
            var tabId = state.tcdoc.rowsTab;
            if (!tabId) {
              rowsHost.replaceChildren(empty(
                '暂无本地表格数据。请使用页面顶部「同步表格数据」。'));
              pagerHost.replaceChildren();
              return;
            }
            var selectedSheet = sheets.find(function (sheet) { return sheet.tab_id === tabId; });
            var isGrid = !!(selectedSheet && (selectedSheet.kind || '').toLowerCase() === 'grid');
            newest.disabled = !!(selectedSheet && selectedSheet.skipped) || isGrid;
            newest.checked = !isGrid && state.tcdoc.rowsNewest;
            newest.title = isGrid ? '普通表格默认按源坐标行序显示；可点击表头排序。'
              : '按日期倒序显示；无日期列时按原行序倒序。取消勾选恢复原顺序。';
            if (selectedSheet && selectedSheet.skipped) {
              var skippedKind = (selectedSheet.kind || '').toLowerCase();
              var skippedNote = skippedKind === 'grid'
                ? '尚未采集，请更新本地表格快照。可用顶部「同步表格数据」重新采集。'
                : '未采集内容。' + ({ dashboard: '图表页', smartcanvas: '文章页' }[skippedKind] || '此类型页面')
                  + '内容暂不支持同步，可用顶部「打开链接」查看线上页面。';
              rowsHost.replaceChildren(empty(
                (selectedSheet.tab_name || tabId) + '：' + skippedNote));
              pagerHost.replaceChildren();
              return;
            }
            var pageSize = visiblePageSize();
            if (rowsPageSize && pageSize !== rowsPageSize) {
              state.tcdoc.rowsPage = Math.floor((state.tcdoc.rowsPage - 1) * rowsPageSize / pageSize) + 1;
            }
            rowsPageSize = pageSize;
            var order = state.tcdoc.rowsSort;
            pagerHost.replaceChildren();
            setLoading(rowsHost, '正在读取表格行…');
            api('/api/tcdoc/table-rows?doc_key='
              + encodeURIComponent(docKey)
              + '&tab_id=' + encodeURIComponent(tabId)
              + '&page=' + state.tcdoc.rowsPage + '&page_size=' + pageSize
              + '&newest=' + (newest.checked ? '1' : '0')
              + '&sort_column=' + encodeURIComponent(order.order)
              + '&direction=' + (order.order ? (order.asc ? 'asc' : 'desc') : '')
              + '&expected_stamp=' + encodeURIComponent(cacheStamp))
              .then(function (rows) {
                if (!rowsHost.isConnected || request !== rowsRequest || state.tcdoc.docKey !== docKey) return;
                if (rows.cache_stamp !== cacheStamp || !rows.sheet || rows.sheet.tab_id !== tabId) {
                  throw new Error('本地表格内容已变化，请刷新页面后重试');
                }
                state.tcdoc.rowsPage = rows.page;
                var sheet = rows.sheet;
                var columns = (sheet.columns || []).map(function (column) {
                  return typeof column === 'string' ? column
                    : (column && column.name) || '';
                }).filter(Boolean);
                if (!columns.length && rows.rows.length
                    && rows.rows[0].values) {
                  columns = Object.keys(rows.rows[0].values);
                }
                if (!rows.total) {
                  rowsHost.replaceChildren(empty('该工作表还没有本地记录，请完成表格同步后再查看。'));
                  return;
                }
                function sortRowsPage() { state.tcdoc.rowsPage = 1; loadRows(); }
                var head = h('tr', null, h('th', null, '行号'));
                columns.forEach(function (column) {
                  head.appendChild(sortableHeader(column, column, order, sortRowsPage));
                });
                var body = h('tbody');
                rows.rows.forEach(function (row) {
                  var tr = h('tr', null,
                    h('td', { class: 'num' }, row.row_no));
                  columns.forEach(function (column) {
                    var value = row.values ? row.values[column] : '';
                    if (value === null || value === undefined) value = '';
                    tr.appendChild(h('td', { class: 'ellipsis', title: String(value),
                      style: 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap' },
                      String(value)));
                  });
                  body.appendChild(tr);
                });
                var table = h('table', { style: 'width:100%;min-width:0;table-layout:fixed' },
                  h('thead', null, head), body);
                var widthBar = h('div', { class: 'toolbar', style: 'margin-top:8px;justify-content:flex-end' });
                rowsHost.replaceChildren(
                  h('div', { class: 'muted small', style: 'margin-bottom:8px' },
                    (sheet.tab_name || tabId) + ' · ' + rows.total + ' 行'),
                  h('div', { class: 'table-wrap' }, table), widthBar);
                var widthColumns = [{ key: 'row_no', label: '行号' }].concat(columns.map(function (column) {
                  return { key: column, label: column };
                }));
                var widthRows = rows.rows.map(function (row) {
                  return Object.assign({ row_no: row.row_no }, row.values || {});
                });
                columnTools(table, widthBar, widthColumns, widthRows, widths,
                  { allowHorizontalScroll: true, menuHost: rowsHost });
                pagerHost.replaceChildren();
                function pageButton(label, page, disabled) {
                  return h('button', { class: 'btn ghost mini', type: 'button', disabled: disabled,
                    onclick: function () { state.tcdoc.rowsPage = page; loadRows(); } }, label);
                }
                if (rows.pages > 1) {
                  pagerHost.appendChild(pageButton('首页', 1, rows.page <= 1));
                  pagerHost.appendChild(pageButton('上一页', rows.page - 1, rows.page <= 1));
                }
                pagerHost.appendChild(h('span', { class: 'muted small' },
                  '第 ' + rows.page + ' / ' + rows.pages + ' 页 · 共 '
                  + String(rows.total).replace(/\B(?=(\d{3})+(?!\d))/g, ' ') + ' 条'));
                if (rows.pages > 1) {
                  pagerHost.appendChild(pageButton('下一页', rows.page + 1, rows.page >= rows.pages));
                  pagerHost.appendChild(pageButton('末页', rows.pages, rows.page >= rows.pages));
                }
              }).catch(function (error) {
                if (!rowsHost.isConnected || request !== rowsRequest || state.tcdoc.docKey !== docKey) return;
                setError(rowsHost, error, loadRows);
              });
          }
          loadRows();
        }

        function renderDailyTab() {
          var docKey = data.selected;
          var view = h('div', { class: 'tcdoc-metrics' });
          var tools = h('div', { class: 'toolbar', style: 'margin:0' });
          var summary = h('span', { class: 'muted small', role: 'status' });
          var toggle = h('button', { class: 'btn', type: 'button',
            disabled: !docKey,
            title: '查看最近 2,000 次采集中的失败记录和补充说明' }, '查看异常');
          var issues = false, request = 0;
          var dailyOrder = { order: '', asc: true }, dailyWidths = [], dailyScroll = 0;
          tabHost.append(view, h('div', { class: 'toolbar tcdoc-metric-bar' },
            summary, toggle, tools));
          toggle.addEventListener('click', function () {
            var previous = view.querySelector('.table-wrap');
            if (!issues && previous) dailyScroll = previous.scrollTop;
            issues = !issues;
            toggle.textContent = issues ? '返回指标' : '查看异常';
            toggle.title = issues ? '返回指标历史' : '查看最近 2,000 次采集中的失败记录和补充说明';
            if (issues) loadIssues();
            else showMetrics();
          });
          showMetrics();

          function showMetrics() {
            ++request;
            summary.textContent = '';
            draw((data.daily || []).slice().reverse(), [
              { key: 'ts', label: '采集时间' }, { key: 'views', label: '浏览量' },
              { key: 'views_delta', label: '浏览增量' }, { key: 'members', label: '成员数' },
              { key: 'members_delta', label: '成员增量' }, { key: 'readers', label: '已查看人数' }
            ], '暂无指标记录，点页面顶部「采集指标」开始第一次采集。');
            var grid = view.querySelector('.table-wrap');
            if (grid) grid.scrollTop = dailyScroll;
          }

          function loadIssues() {
            var ticket = ++request;
            function currentRequest() {
              return view.isConnected && request === ticket && state.tcdoc.docKey === docKey;
            }
            tools.replaceChildren();
            setLoading(view, '正在读取采集结果…');
            api('/api/tcdoc/snapshots?doc_key=' + encodeURIComponent(docKey) + '&limit=2000')
              .then(function (result) {
                if (!currentRequest()) return;
                var rows = result.rows || [];
                var problems = rows.filter(function (row) { return !row.ok || row.message; }).reverse();
                if (rows.length) summary.textContent = '最近 ' + fmtNumber(rows.length) + ' 次采集，有 '
                  + fmtNumber(problems.length) + ' 条失败或带说明的记录';
                draw(problems, [{ key: 'ts', label: '采集时间' }, { key: 'ok', label: '状态', bool: true },
                  { key: 'message', label: '说明' }], rows.length ? '最近的采集没有异常。' : '尚无采集记录，可点「采集指标」开始。');
              }).catch(function (error) {
                if (currentRequest()) setError(view, error, loadIssues);
              });
          }

          function draw(rows, columns, emptyText) {
            tools.replaceChildren();
            if (!rows.length) {
              view.replaceChildren(empty(emptyText));
              return;
            }
            var order = issues ? { order: '', asc: true } : dailyOrder;
            var widths = issues ? [] : dailyWidths;
            function redraw() {
              var head = h('tr'), body = h('tbody');
              columns.forEach(function (column) {
                var th = sortableHeader(column.label, column.key, order, redraw);
                if (!issues && column.key !== 'ts') th.classList.add('num');
                head.appendChild(th);
              });
              sortRows(rows, columns, order).forEach(function (row) {
                var tr = h('tr');
                columns.forEach(function (column) {
                  var value = row[column.key];
                  if (column.key === 'ts') tr.appendChild(h('td', null, fmtTime(value)));
                  else if (column.key === 'ok') tr.appendChild(h('td', null,
                    h('span', { class: 'badge ' + (value ? '' : 'warn') }, value ? '有说明' : '失败')));
                  else if (column.key === 'message') tr.appendChild(h('td', { title: value,
                    style: 'white-space:normal;overflow-wrap:anywhere' }, value || '未记录失败原因'));
                  else tr.appendChild(h('td', { class: 'num' }, metricNumber(value)));
                });
                body.appendChild(tr);
              });
              var table = h('table', { class: issues ? 'db-table tcdoc-issues' : 'db-table tcdoc-daily' },
                h('thead', null, head), body);
              view.replaceChildren(h('div', { class: 'table-wrap' }, table));
              tools.replaceChildren();
              columnTools(table, tools, columns, rows, widths, { menuHost: view });
            }
            redraw();
          }
        }

        function renderRevisionTab(target) {
          target = target || tabHost;
          var key = state.tcdoc.docKey;
          setLoading(target, '正在读取修订记录…');
          return api('/api/tcdoc/revisions?doc_key='
            + encodeURIComponent(key) + '&limit=500')
            .then(function (result) {
              if (!target.isConnected || key !== state.tcdoc.docKey) return;
              var meta = result.meta || {};
              var info = '共 ' + fmtNumber(result.total) + ' 条'
                + (meta.fetched_at ? ' · 拉取于 ' + fmtTime(meta.fetched_at) : '')
                + (meta.complete ? '' : ' · 未完整拉取');
              if (!(result.rows || []).length) {
                target.replaceChildren(
                  h('div', { class: 'muted small', style: 'margin-bottom:8px' },
                    info),
                  empty('暂无本地修订记录，可先抓取修订记录。'));
                return;
              }
              var body = h('tbody');
              result.rows.forEach(function (row) {
                body.appendChild(h('tr', null,
                  h('td', null, row.ts || '-'),
                  h('td', null, row.version || '-'),
                  h('td', null, row.author || '-'),
                  h('td', { class: 'num' }, row.rev == null ? '-' : row.rev),
                  h('td', null, row.type || '-')));
              });
              target.replaceChildren(
                h('div', { class: 'muted small', style: 'margin-bottom:8px' },
                  info),
                h('div', { class: 'table-wrap' },
                  h('table', null, h('thead', null, h('tr', null,
                    h('th', null, '时间'), h('th', null, '版本'),
                    h('th', null, '编辑人'), h('th', { class: 'num' }, '修订号'),
                    h('th', null, '类型'))), body)));
            }).catch(function (error) {
              if (target.isConnected && key === state.tcdoc.docKey) {
                setError(target, error, function () { renderRevisionTab(target); });
              }
            }).then(function () {
              return target.isConnected && !target.querySelector('.error');
            });
        }

        function renderMembersTab(target) {
          target = target || tabHost;
          var key = state.tcdoc.docKey;
          setLoading(target, '正在读取成员名单…');
          return api('/api/tcdoc/members?doc_key='
            + encodeURIComponent(key) + '&limit=5000')
            .then(function (result) {
              if (!target.isConnected || key !== state.tcdoc.docKey) return;
              var meta = result.meta || {};
              var users = result.users || [];
              var complete = meta.complete === true || meta.complete === 1;
              var info = '共 ' + fmtNumber(result.total) + ' 人'
                + (meta.fetched_at ? ' · 拉取于 ' + fmtTime(meta.fetched_at) : '')
                + (meta.unique != null ? ' · 累计 ' + fmtNumber(meta.unique) + ' 人'
                  : '')
                + (meta.complete === false || meta.complete === 0
                  ? ' · 上次采集未完整' : complete
                    ? ' · 上次采集完整' : ' · 采集完整性未知');
              if (users.length < Number(result.total || 0)) {
                info += ' · 本次显示 ' + fmtNumber(users.length) + ' / '
                  + fmtNumber(result.total) + ' 人（已截断）';
              }
              if (!users.length) {
                target.replaceChildren(
                  h('div', { class: 'muted small', style: 'margin-bottom:8px' },
                    info),
                  empty(complete && !Number(result.total || 0)
                    ? '本地成员名单为空（上次采集完整）。'
                    : '暂无本地成员名单，可先抓取全部成员。'));
                return;
              }
              var body = h('tbody');
              users.forEach(function (user) {
                body.appendChild(h('tr', null,
                  h('td', null, user.name || '-'),
                  h('td', null, user.role || '-'),
                  h('td', null, user.source || '-'),
                  h('td', { class: 'ellipsis' }, user.uid || '-'),
                  h('td', null, user.corp_name || '-')));
              });
              target.replaceChildren(
                h('div', { class: 'muted small', style: 'margin-bottom:8px' },
                  info),
                h('div', { class: 'table-wrap' },
                  h('table', null, h('thead', null, h('tr', null,
                    h('th', null, '昵称'), h('th', null, '权限等级'),
                    h('th', null, '账号来源'), h('th', null, 'UID'),
                    h('th', null, '企业'))), body)));
            }).catch(function (error) {
              if (target.isConnected && key === state.tcdoc.docKey) {
                setError(target, error, function () { renderMembersTab(target); });
              }
            }).then(function () {
              return target.isConnected && !target.querySelector('.error');
            });
        }

        function renderDocsTab() {
          window.MaintenanceActions.mountDocuments(tabHost, maintenanceHelpers(), {
            selected: data.selected, overview: data.docs || [],
            onChanged: function (key) { state.tcdoc.docKey = key; renderTcdoc(root); }
          });
        }

        function renderWritebackTab(toolbar) {
          var writeHost = h('div');
          var pushHost = h('div', { style: 'margin-top:12px' });
          tabHost.appendChild(writeHost);
          tabHost.appendChild(pushHost);
          renderTcdocWriteback(writeHost, toolbar);
          renderTcdocPushHistory(pushHost, data.push_history || []);
        }
      }).catch(function (error) {
        if (root.isConnected && generation === tcdocRenderGeneration) {
          if (!root.isConnected || state.route !== 'tcdoc' || generation !== tcdocRenderGeneration) return;
          setError(root, error, function () { renderTcdoc(root); });
        }
      });
  }

  function renderTcdocPushHistory(host, entries) {
    if (!entries.length) {
      host.appendChild(empty('暂无推送记录。'));
      return;
    }
    var body = h('tbody');
    entries.forEach(function (entry) {
      body.appendChild(h('tr', null,
        h('td', null, fmtTime(entry.time)),
        h('td', null, entry.tab_name || entry.tab_id || '-'),
        h('td', null, entry.source || '-'),
        h('td', null, h('span', {
          class: 'badge ' + (entry.status === '成功' ? 'ok' : 'warn')
        }, entry.status || '-')),
        h('td', { class: 'num' }, fmtNumber(entry.added)),
        h('td', { class: 'num' }, fmtNumber(entry.images)),
        h('td', { class: 'num' }, fmtNumber(entry.failed))));
    });
    host.appendChild(h('div', { class: 'card-title' }, '推送历史'));
    host.appendChild(h('div', { class: 'table-wrap' },
      h('table', null, h('thead', null, h('tr', null,
        h('th', null, '时间'), h('th', null, '子表'), h('th', null, '来源'),
        h('th', null, '状态'), h('th', { class: 'num' }, '新增'),
        h('th', { class: 'num' }, '图片'),
        h('th', { class: 'num' }, '失败'))), body)));
  }

  function confirmTcdocReview(data) {
    return new Promise(function (resolve) {
      var dialog = h('dialog', { class: 'card', 'aria-label': '确认腾讯文档校对结果',
        style: 'width:min(840px,92vw);max-height:86vh;overflow:auto;margin:auto;color:inherit;overflow-wrap:anywhere' });
      var cancel = h('button', { type: 'button', class: 'btn', autofocus: true }, '取消');
      var records = data.records || data.rows || [];
      var count = records.filter(function (r) { return !r.operation || r.operation === 'add'; }).length;
      var action = data.mode === 'delete' ? '删除' : data.mode === 'edit' ? '修改' : '新增';
      var confirm = h('button', { type: 'button', class: 'btn primary' }, '确认' + action + ' ' + count + ' 条');
      dialog.appendChild(h('div', { class: 'card-title' }, '腾讯文档校对 · ' + (data.tab_name || data.name)));
      dialog.appendChild(h('p', { class: 'muted small' }, data.mode === 'delete' ? '删除后无法在此撤销。请逐条核对标题和记录 ID。'
        : data.mode === 'edit' ? '提交前将重查旧值。' : '方案 · ' + data.plan_name + '。已有记录跳过，新增后逐条读回。'));
      records.forEach(function (r) {
        var lines = [];
        if (r.message) lines.push(r.message);
        if (r.record_id || r.key) lines.push(r.record_id || r.key);
        if (r.record_ids && r.record_ids.length) lines.push(r.record_ids.join('、'));
        (r.changes || []).forEach(function (i) { lines.push(i.title + ' · ' + i.old + ' → ' + i.value); });
        Object.keys(r.values || {}).forEach(function (name) { lines.push(name + ' · ' + r.values[name]); });
        Object.keys(r.images || {}).forEach(function (name) { lines.push(name + ' · ' + r.images[name].join('、')); });
        if (r.missing_images) lines.push('缺图 ' + r.missing_images + ' 张');
        if (r.comment_note) lines.push(r.comment_note);
        Object.keys(r.skipped_fields || {}).forEach(function (name) { lines.push(name + ' · ' + r.skipped_fields[name]); });
        var section = h('details', { open: records.length < 4 || data.mode === 'delete' },
          h('summary', null, (r.operation === 'skip' ? '跳过' : action) + ' · ' + r.title
            + (r.message ? ' · ' + r.message : '')),
          h('p', { style: 'white-space:pre-wrap' }, lines.join('\n')));
        dialog.appendChild(section);
      });
      var names = Object.keys(data.new_options || {});
      confirm.disabled = !count || !!names.length;
      if (names.length) {
        var approve = h('input', { type: 'checkbox' });
        dialog.appendChild(h('p', null, names.map(function (col) {
          return col + ' · ' + data.new_options[col].join('、');
        }).join(' / ')));
        dialog.appendChild(h('label', { class: 'check' }, approve, ' 本次允许新增以上下拉选项'));
        approve.addEventListener('change', function () { confirm.disabled = !approve.checked || !count; });
      }
      dialog.appendChild(h('div', { class: 'toolbar', style: 'margin-top:12px' }, cancel, confirm));
      cancel.onclick = function () { dialog.close(); };
      confirm.onclick = function () { dialog.close('confirmed'); };
      dialog.addEventListener('close', function () { dialog.remove(); resolve(dialog.returnValue === 'confirmed'); });
      document.body.appendChild(dialog);
      dialog.showModal();
    });
  }

  function renderTcdocEdit(host) {
    var viewId = null, generation = 0;
    var rows = [];
    var selected = new Set();
    var tabSel = h('select', { class: 'select' },
      h('option', { value: 'official' }, '官方动态'),
      h('option', { value: 'live' }, '直播记录'));
    var query = h('input', {
      class: 'input', placeholder: '按标题 / 时间 / 账号筛选',
      style: 'min-width:200px'
    });
    var loadBtn = h('button', { class: 'btn', type: 'button' }, '读取云端记录');
    var delBtn = h('button', {
      class: 'btn', type: 'button', disabled: true
    }, '删除选中');
    var selInfo = h('span', { class: 'muted small' }, '未选择');
    var note = h('div', { class: 'muted small', style: 'margin:8px 0' },
      '正在读取腾讯文档…');
    var tableHost = h('div');
    var gateOk = true;
    var gateText = '';

    function updateSel() {
      selInfo.textContent = selected.size ? '已选 ' + selected.size + ' 条' : '未选择';
      delBtn.disabled = !selected.size || !gateOk;
    }

    function render() {
      if (!rows.length) {
        tableHost.replaceChildren(empty('没有符合条件的记录。'));
        return;
      }
      var keys = Object.keys(rows[0].summary || {});
      var head = h('tr');
      head.appendChild(h('th', null, '选择'));
      head.appendChild(h('th', null, '记录 ID'));
      keys.forEach(function (key) { head.appendChild(h('th', null, key)); });
      head.appendChild(h('th', null, '操作'));
      function mark() {
        tableHost.querySelectorAll('tbody tr').forEach(function (tr) {
          var rid = tr.getAttribute('data-rid');
          tr.classList.toggle('selected', selected.has(rid));
        });
      }
      var body = h('tbody');
      rows.forEach(function (row) {
        var box = h('input', {
          type: 'checkbox', checked: selected.has(row.record_id)
        });
        box.addEventListener('change', function () {
          if (box.checked) selected.add(row.record_id);
          else selected.delete(row.record_id);
          updateSel();
          mark();
        });
        var editBtn = h('button', {
          class: 'btn mini', type: 'button'
        }, '修改');
        editBtn.addEventListener('click', function () {
          if (!gateOk) {
            toast('需要先完成「同步前刷新」或在桌面端开启跳过同步前刷新', 'warning');
            return;
          }
          openEditor(row);
        });
        var cells = [h('td', null, box),
          h('td', { class: 'ellipsis' }, row.record_id.slice(0, 12))];
        keys.forEach(function (key) {
          cells.push(h('td', { class: 'ellipsis' },
            (row.summary || {})[key] || ''));
        });
        cells.push(h('td', null, editBtn));
        var tr = h('tr', { 'data-rid': row.record_id }, cells);
        if (selected.has(row.record_id)) tr.classList.add('selected');
        body.appendChild(tr);
      });
      tableHost.replaceChildren(h('div', { class: 'table-wrap' },
        h('table', { class: 'db-table' },
          h('thead', null, head), body)));
    }

    function openEditor(row) {
      var initialView = viewId;
      var overlay = h('div', { class: 'preview-overlay' });
      overlay.addEventListener('click', function (event) {
        if (event.target === overlay) overlay.remove();
      });
      var inputs = {};
      var form = h('div');
      Object.keys(row.values || {}).forEach(function (title) {
        var input = h('textarea', { class: 'textarea', rows: 2 });
        input.value = row.values[title] || '';
        inputs[title] = input;
        form.appendChild(h('div', {
          class: 'muted small', style: 'margin-top:8px'
        }, title));
        form.appendChild(input);
      });
      var diffBox = h('div');
      var submit = h('button', {
        class: 'btn primary', type: 'button'
      }, '预览改动');
      submit.addEventListener('click', function () {
        var values = {};
        Object.keys(inputs).forEach(function (title) {
          if (inputs[title].value.trim() !== (row.values[title] || '').trim()) values[title] = inputs[title].value.trim();
        });
        if (!Object.keys(values).length) { toast('没有改动', 'warning'); return; }
        var tab = tabSel.value;
        submit.disabled = true;
        post('/api/tcdoc/edit/review', { tab: tab, mode: 'edit', record_ids: [row.record_id],
          view_id: initialView, values: values }).then(async function (review) {
          if (!overlay.isConnected || !await confirmTcdocReview(review)) return null;
          if (!overlay.isConnected || tab !== tabSel.value || initialView !== viewId || Object.keys(inputs).some(function (title) {
            return inputs[title].value.trim() !== (Object.hasOwn(values, title) ? values[title] : (row.values[title] || '').trim());
          })) throw new Error('编辑内容已变化，请重新校对');
          return post('/api/tcdoc/edit/update', { tab: tab, record_id: row.record_id, values: values,
            preview_id: review.preview_id, confirmed: true });
        }).then(function (result) {
          if (!result) { submit.disabled = false; return; }
          overlay.remove();
          toast(result.summary, result.verified ? 'success' : 'warning');
          load();
        }).catch(function (error) {
          submit.disabled = false;
          toast('修改失败：' + error.message, 'error');
        });
      });
      overlay.appendChild(h('div', { class: 'preview-box' },
        h('div', { class: 'toolbar' },
          h('span', { class: 'row-title' }, '修改记录'),
          h('span', { style: 'flex:1' }),
          submit,
          h('button', {
            class: 'btn', type: 'button',
            onclick: function () { overlay.remove(); }
          }, '关闭')),
        h('div', { class: 'muted small', style: 'margin-top:4px' },
          '记录 ' + row.record_id + ' · ' + (tabSel.value === 'live'
            ? '直播记录' : '官方动态') + ' · 只列出文本列'),
        form, diffBox));
      document.body.appendChild(overlay);
    }

    function load() {
      selected.clear();
      updateSel();
      var request = ++generation;
      gateOk = false;
      viewId = null;
      setLoading(tableHost, '正在读取腾讯文档…');
      post('/api/tcdoc/edit/preview', {
        tab: tabSel.value, query: query.value.trim(), limit: 200
      }).then(function (data) {
        if (generation !== request) return;
        viewId = data.view_id;
        rows = data.rows || [];
        var refresh = data.refresh || {};
        gateOk = !!viewId && !!refresh.allowed;
        gateText = gateOk ? '' : ('当前不可写：' + (refresh.message || '需要先同步前刷新'));
        note.textContent = '「' + data.name + '」共 ' + fmtNumber(data.total)
          + ' 条，显示 ' + fmtNumber(data.shown) + ' 条（' + data.doc_name
          + ' · ' + data.tab_id + '）· ' + data.note
          + (gateText ? ' · ' + gateText : '');
        updateSel();
        render();
      }).catch(function (error) {
        if (generation !== request) return;
        setError(tableHost, error, load);
      });
    }

    loadBtn.addEventListener('click', load);
    tabSel.addEventListener('change', load);
    query.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') load();
    });
    delBtn.addEventListener('click', function () {
      var ids = Array.from(selected);
      if (!ids.length) return;
      if (!gateOk) {
        toast('需要先完成「同步前刷新」或在桌面端开启跳过同步前刷新', 'warning');
        return;
      }
      delBtn.disabled = true;
      var tab = tabSel.value, source = viewId;
      post('/api/tcdoc/edit/review', { tab: tab, mode: 'delete', record_ids: ids, view_id: source })
        .then(async function (review) {
          if (!delBtn.isConnected || !await confirmTcdocReview(review)) return null;
          if (!delBtn.isConnected || source !== viewId || tab !== tabSel.value ||
              JSON.stringify(ids) !== JSON.stringify(Array.from(selected))) throw new Error('勾选已变化，请重新校对');
          return post('/api/tcdoc/edit/delete', { tab: tab, record_ids: ids, preview_id: review.preview_id, confirmed: true });
        }).then(function (result) {
        if (!result) { updateSel(); return; }
        toast(result.summary, result.verified ? 'success' : 'warning');
        load();
      }).catch(function (error) {
        load();
        toast('删除失败：' + error.message, 'error');
      });
    });

    host.appendChild(h('div', { class: 'card' },
      h('div', { class: 'toolbar' },
        h('span', { class: 'muted small' }, '表'), tabSel,
        h('span', { class: 'muted small' }, '筛选'), query,
        loadBtn, h('span', { style: 'flex:1' }), selInfo, delBtn),
      h('div', { class: 'muted small', style: 'margin-top:6px' },
        '只允许「官方动态」「直播记录」的行级修改 / 删除，按记录 ID 操作；'
        + '修改仅限文本列，删除与修改都要先预览再确认，写后读回核对。'),
      note, tableHost));
    load();
  }

  function renderTcdocWriteback(host, toolbar) {
    var source = h('select', { class: 'select', 'aria-label': '记录来源' },
      h('option', { value: 'cloud' }, '云端记录'),
      h('option', { value: 'collected', selected: state.tcdoc.mappingMode === 'collected' }, '本地采集记录'));
    toolbar.append(h('span', { class: 'muted small' }, '记录来源'), source);
    function showSource() {
      state.tcdoc.mappingMode = source.value;
      var body = h('div');
      host.replaceChildren(body);
      if (source.value === 'collected') renderTcdocCollectedWriteback(body);
      else window.renderTcdocMapping(body, { h: h, api: api, post: post, toast: toast,
        pager: pager, columnTools: columnTools, cycleSort: cycleSort, watchJob: watchJob, empty: empty });
    }
    source.addEventListener('change', showSource);
    showSource();
  }

  function renderTcdocCollectedWriteback(host) {
    host.replaceChildren(
      h('div', { class: 'card-title' }, '写回（白名单两表 · 单条新增）'),
      h('div', { class: 'loading' }, '正在读取写回状态…'));
    var writeJobHost = h('div');
    var writeResultHost = h('div');
    Promise.all([
      api('/api/tcdoc/writeback/status'),
      api('/api/tcdoc/writeback/preview?tab='
        + encodeURIComponent(state.tcdoc.writeTab)
        + '&days=' + state.tcdoc.writeDays + '&limit=100')
    ]).then(function (results) {
      var status = results[0] || {};
      var preview = results[1] || {};
      var refresh = preview.refresh || status.refresh || {};
      var allowed = !!refresh.allowed;
      var tabs = h('div', { class: 'tabs' });
      (status.targets || []).forEach(function (target) {
        tabs.appendChild(h('button', {
          class: 'tab' + (state.tcdoc.writeTab === target.key ? ' active' : ''),
          type: 'button',
          onclick: function () {
            state.tcdoc.writeTab = target.key;
            state.tcdoc.writeKey = '';
            renderTcdocCollectedWriteback(host);
          }
        }, target.name));
      });
      var daysSelect = h('select', { class: 'select' },
        [30, 90, 180, 365].map(function (value) {
          return h('option', {
            value: String(value),
            selected: value === state.tcdoc.writeDays
          }, value + ' 天');
        }));
      daysSelect.addEventListener('change', function () {
        state.tcdoc.writeDays = Number(daysSelect.value);
        state.tcdoc.writeKey = '';
        renderTcdocCollectedWriteback(host);
      });
      var rows = preview.rows || [];
      var known = new Set(rows.map(function (row) { return row.key; }));
      if (!known.has(state.tcdoc.writeKey)) state.tcdoc.writeKey = '';
      var body = h('tbody');
      rows.forEach(function (row) {
        var radio = h('input', {
          type: 'radio', name: 'tcdocWriteKey',
          checked: state.tcdoc.writeKey === row.key
        });
        radio.addEventListener('change', function () {
          state.tcdoc.writeKey = row.key;
          updateWriteButton();
        });
        var link = row.link
          ? h('a', { href: row.link, target: '_blank',
            rel: 'noopener noreferrer' }, '打开')
          : '-';
        body.appendChild(h('tr', null,
          h('td', null, radio),
          h('td', null, row.time || '-'),
          h('td', { class: 'ellipsis', title: row.title || '' },
            row.title || '-'),
          h('td', null, (row.account || '-')
            + (row.platform ? ' / ' + row.platform : '')),
          h('td', { class: 'muted small' }, link),
          h('td', { class: 'num' }, row.images || 0),
          h('td', { class: 'muted small' }, row.flag || '')));
      });
      var table = rows.length
        ? h('div', { class: 'table-wrap' },
          h('table', { class: 'db-table' },
            h('thead', null, h('tr', null,
              h('th', { style: 'width:36px' }, ''),
              h('th', null, '时间'), h('th', null, '标题'),
              h('th', null, '账号 / 平台'), h('th', null, '链接'),
              h('th', { class: 'num' }, '图片'),
              h('th', null, '标记'))), body))
        : empty('当前范围内没有待写记录。可切换表或调整时间范围后重新加载。');
      var summary = h('span', { class: 'muted small' },
        '待写 ' + fmtNumber(preview.total || 0) + ' 条'
        + (preview.truncated ? '（仅显示前 100 条）' : '')
        + (preview.stats && preview.stats.since
          ? ' · 自 ' + preview.stats.since : ''));
      var writeBtn = h('button', {
        class: 'btn primary', type: 'button'
      }, '写入选中 1 条');

      function updateWriteButton() {
        writeBtn.disabled = !state.tcdoc.writeKey || !allowed;
      }

      writeBtn.addEventListener('click', function () {
        var row = rows.filter(function (item) {
          return item.key === state.tcdoc.writeKey;
        })[0];
        if (!row) {
          toast('请先选择一条待写记录', 'warning');
          return;
        }
        if (!allowed) {
          toast('数据未刷新：请先在桌面端完成同步前刷新或开启跳过同步前刷新',
            'warning');
          return;
        }
        var request = { tab: state.tcdoc.writeTab, key: row.key, days: state.tcdoc.writeDays };
        writeBtn.disabled = true;
        post('/api/tcdoc/writeback/review', request).then(async function (review) {
          if (!writeBtn.isConnected || !await confirmTcdocReview(review)) return null;
          if (!writeBtn.isConnected || request.tab !== state.tcdoc.writeTab || request.days !== state.tcdoc.writeDays
              || request.key !== state.tcdoc.writeKey) throw new Error('记录已变化，请重新校对');
          return post('/api/tcdoc/writeback/upload', Object.assign({}, request, { preview_id: review.preview_id, confirmed: true }));
        }).then(function (data2) {
          if (!data2) { updateWriteButton(); return; }
          watchJob(writeJobHost, data2.job, function (job) {
            writeBtn.disabled = false;
            var result = job.result || {};
            toast(result.summary || '写回完成',
              result.verified ? 'success' : 'info');
            var notes = [];
            if (result.summary) notes.push(result.summary);
            if (result.record_ids && result.record_ids.length) {
              notes.push('record_id：' + result.record_ids.join('、'));
            }
            if (result.error) notes.push('原因：' + result.error);
            if (result.note) notes.push(result.note);
            writeResultHost.replaceChildren(h('div', {
              class: 'muted small', style: 'margin-top:12px'
            }, notes.join('；') || '写回完成'));
            state.tcdoc.writeKey = '';
            renderTcdocCollectedWriteback(host);
          }, {
            onSettled: function (job) {
              writeBtn.disabled = false;
              if (job.status === 'cancelled') toast('写回已取消', 'info');
              if (job.status === 'error') {
                toast('写回失败：' + job.error, 'error');
              }
            }
          });
        }).catch(function (error) {
          writeBtn.disabled = false;
          toast('写回失败：' + error.message, 'error');
        });
      });

      updateWriteButton();
      host.replaceChildren(
        h('div', { class: 'card-title' }, '写回（白名单两表 · 单条新增）'),
        h('div', { class: 'muted small' }, status.note || ''),
        h('div', { class: 'muted small', style: 'margin-top:4px' },
          '目标固定为《' + (status.doc_name || '封茗囧菌数据汇总库')
          + '》，与上方文档选择无关。'),
        h('div', { class: 'toolbar', style: 'margin:8px 0' },
          h('span', { class: 'badge ' + (allowed ? 'ok' : 'warn') },
            allowed ? '数据已刷新' : '需要先刷新'),
          h('span', { class: 'muted small' }, refresh.message || ''),
          h('span', { style: 'flex:1' }),
          h('button', {
            class: 'btn', type: 'button',
            onclick: function () { renderTcdocCollectedWriteback(host); }
          }, '重新加载')),
        tabs,
        h('div', { class: 'toolbar' },
          h('span', { class: 'muted small' }, '时间范围'), daysSelect,
          summary, h('span', { style: 'flex:1' }), writeBtn),
        table,
        writeJobHost,
        writeResultHost);
    }).catch(function (error) {
      host.replaceChildren(
        h('div', { class: 'card-title' }, '写回（白名单两表 · 单条新增）'),
        h('div', { class: 'error' }, '写回状态加载失败：' + error.message,
          h('div', { class: 'small', style: 'margin-top:8px' },
            '请确认本地腾讯文档数据与登录状态后重试。'),
          h('button', {
            class: 'btn', type: 'button', style: 'margin-top:8px',
            onclick: function () { renderTcdocCollectedWriteback(host); }
          }, '重试')));
    });
  }

  function init() {
    document.querySelectorAll('.nav-item').forEach(function (button) {
      button.addEventListener('click', function () { navigate(button.dataset.route); });
    });
    document.getElementById('themeBtn').addEventListener('click', toggleTheme);
    document.getElementById('accountConfigBtn').onclick = function () {
      window.openAccountConfig({ h: h, api: api, post: post, toast: toast });
    };
    document.getElementById('refreshBtn').addEventListener('click', function () {
      navigate(state.route);
    });
    document.getElementById('menuBtn').addEventListener('click', function () {
      sidebar.classList.toggle('open');
      scrim.classList.toggle('show', sidebar.classList.contains('open'));
    });
    scrim.addEventListener('click', function () {
      sidebar.classList.remove('open');
      scrim.classList.remove('show');
    });
    applyTheme();
    var hash = (location.hash || '').replace(/^#\/?/, '');
    navigate(routes[hash] ? hash : 'home');
    api('/api/health').then(function () {
      document.getElementById('serverDot').className = 'dot ok';
      document.getElementById('serverState').textContent = '服务已连接';
    }).catch(function () {
      document.getElementById('serverDot').className = 'dot bad';
      document.getElementById('serverState').textContent = '服务未连接';
    });
  }

  document.getElementById('gateSubmit').addEventListener('click', function () {
    var value = gateToken.value.trim();
    if (!value) { gateError.textContent = '请输入访问令牌'; return; }
    gateError.textContent = '';
    login(value, function () {
      gate.classList.add('hidden');
      init();
    }, function (message) {
      gateError.textContent = message;
    });
  });
  gateToken.addEventListener('keydown', function (event) {
    if (event.key === 'Enter') document.getElementById('gateSubmit').click();
  });

  window.addEventListener('pagehide', function () {
    if (state.image_sorter && state.image_sorter.playbackController) {
      state.image_sorter.playbackController.leave();
    }
  });

  function clearStaleSession() {
    localStorage.removeItem('webui-ticket');
    token = '';
    showGate('会话已过期或失效，请重新输入访问令牌。');
  }

  if (urlToken) {
    history.replaceState(null, '', location.pathname + (location.hash || ''));
    login(urlToken, function () {
      init();
    }, function (message) {
      showGate(message);
    });
  } else if (!token) {
    showGate('请从 config/webui_url.txt 打开完整地址，或粘贴令牌。');
  } else {
    init();
  }
})();
