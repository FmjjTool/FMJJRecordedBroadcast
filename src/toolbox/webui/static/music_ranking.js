(function () {
  'use strict';

  // This page keeps presentation state only; every read uses the shared L3 use case.
  var FALLBACK_KEYWORD = '甜妹感 封茗囧菌';
  var state = { keyword: FALLBACK_KEYWORD, defaultKeyword: FALLBACK_KEYWORD, edited: false,
    search: null, selected: null, outcome: null,
    task: null, retry: null, message: '', warning: false, expanded: -1 };
  var view = null;
  var watchSequence = 0;

  function loadDefaultKeyword() {
    if (!view || !view.ctx.api) return;
    var current = view;
    view.ctx.api('/api/music-ranking/default').then(function (data) {
      if (!live() || view !== current) return;
      var keyword = data && typeof data.keyword === 'string' ? data.keyword.trim() : '';
      if (!keyword || keyword.length > 120 || /[\x00-\x1f\x7f]/.test(keyword)) return;
      state.defaultKeyword = keyword;
      var input = view.input;
      if (input) {
        input.placeholder = keyword;
        if (!state.edited && state.keyword !== keyword) {
          state.keyword = keyword;
          input.value = keyword;
        }
      } else if (!state.edited && state.keyword !== keyword) {
        state.keyword = keyword;
        render();
      }
    }).catch(function () {});
  }

  function mount(root, ctx) {
    view = { root: root, ctx: ctx };
    render();
    loadDefaultKeyword();
  }

  function live() {
    return view && view.root.isConnected && view.ctx.current();
  }

  function duration(value) {
    if (!Number.isFinite(value) || value <= 0) return '';
    var seconds = Math.floor(value);
    var minutes = Math.floor(seconds / 60);
    return (minutes >= 60 ? Math.floor(minutes / 60) + ':' + String(minutes % 60).padStart(2, '0')
      : String(minutes)) + ':' + String(seconds % 60).padStart(2, '0');
  }

  function songMeta(song) {
    return [song.artist || '歌手未提供', song.album || '专辑未提供', duration(song.duration)]
      .filter(Boolean).join(' · ');
  }

  function applyResult(task, result) {
    if (!result || typeof result !== 'object') throw new Error('查询结果无法读取，请重试。');
    state.warning = false;
    if (task.kind === 'search') {
      if (!Array.isArray(result.songs) || !Number.isInteger(result.page)
          || !Number.isInteger(result.total) || result.songs.length > 20) {
        throw new Error('搜索结果无法读取，请重试。');
      }
      state.search = { keyword: task.payload.keyword, data: result };
      state.selected = null;
      state.outcome = null;
      state.message = result.songs.length ? '请选择歌曲的具体版本查看榜单。' : '没有找到匹配的歌曲，请换个关键词。';
    } else {
      if (!Array.isArray(result.platforms) || result.platforms.length > 100
          || result.album_audio_id !== task.payload.album_audio_id
          || ['complete', 'partial', 'unavailable'].indexOf(result.details_status) < 0
          || (result.details_status !== 'complete' && (!result.details_error
            || typeof result.details_error.message !== 'string' || result.details_error.message.length > 500))) {
        throw new Error('榜单结果无法读取，请重试。');
      }
      state.outcome = result;
      state.expanded = result.platforms.length ? 0 : -1;
      task.incomplete = result.details_status !== 'complete';
      state.warning = task.incomplete;
      if (task.incomplete) {
        var retained = result.detail_count > 0 ? '上榜概览和 ' + result.detail_count + ' 条明细' : '上榜概览';
        state.message = result.details_error.message + '。已保留' + retained + '。';
      } else {
        state.message = result.platforms.length ? '榜单查询已完成。' : '平台暂未返回这首歌的榜单记录。';
        if (result.used_standard_fallback === true) {
          state.message = '酷狗概念版登录已失效，已改用酷狗主版查询。' + state.message;
        }
      }
    }
    task.succeeded = true;
  }

  function attachTask(host, task) {
    if (!task.id) return;
    var sequence = ++watchSequence;
    task.watcher = sequence;
    function current() { return state.task === task && task.watcher === sequence; }
    view.ctx.watchJob(host, task.id, function (job) {
      if (!current()) return;
      try { applyResult(task, job.result); }
      catch (error) { task.resultError = error.message; }
    }, {
      cancelable: true, indeterminate: true, clearPollErrorOnSuccess: true,
      onSettled: function (job) {
        if (!current()) return;
        state.task = null;
        if (!task.succeeded) {
          state.retry = task;
          state.warning = job.status !== 'cancelled';
          state.message = task.resultError || (job.status === 'cancelled'
            ? '查询已取消，可重新查询。' : '查询失败，请检查网络后重试。');
        } else state.retry = task.incomplete ? task : null;
        render();
      },
      onPollError: function () {
        if (!current()) return;
        task.pollError = true;
        state.message = '暂时无法读取任务状态。可重读状态，当前查询仍可能在运行。';
        state.warning = true;
        showNotice();
      }
    });
  }

  function start(kind, payload, song) {
    if (state.task || !live()) return;
    var ctx = view.ctx;
    var task = { kind: kind, payload: payload, song: song || null, id: null };
    state.task = task;
    state.retry = null;
    state.message = kind === 'search' ? '正在搜索歌曲…' : '正在读取榜单成就…';
    state.warning = false;
    if (kind === 'query') {
      if (!state.selected || state.selected.album_audio_id !== payload.album_audio_id) state.outcome = null;
      state.selected = song;
    }
    render();
    ctx.post('/api/music-ranking/' + kind, payload).then(function (data) {
      if (state.task !== task) return;
      if (!data || typeof data.job !== 'string' || !/^[0-9a-f]{12}$/.test(data.job)) {
        throw new Error('查询任务未能创建，请重试。');
      }
      task.id = data.job;
      render();
    }).catch(function () {
      if (state.task !== task) return;
      state.task = null;
      state.retry = task;
      state.warning = true;
      state.message = '查询请求未确认，请检查连接后重试。';
      render();
    });
  }

  function showNotice() {
    if (!live() || !view.notice) return;
    var h = view.ctx.h;
    var task = state.task;
    view.notice.className = state.warning ? 'error' : 'muted small';
    view.notice.setAttribute('role', state.warning ? 'alert' : 'status');
    view.notice.replaceChildren(state.message);
    if (task && task.pollError) {
      view.notice.appendChild(h('button', { class: 'btn', type: 'button', style: 'margin-left:8px',
        onclick: function () {
          if (state.task !== task) return;
          task.pollError = false;
          state.message = '正在重读查询状态…';
          state.warning = false;
          render();
        } }, '重读任务状态'));
    } else if (!task && state.retry) {
      var retry = state.retry;
      view.notice.appendChild(h('button', { class: 'btn', type: 'button', style: 'margin-left:8px',
        onclick: function () { start(retry.kind, retry.payload, retry.song); } }, '重新查询'));
    }
  }

  function render() {
    if (!live()) return;
    var h = view.ctx.h;
    var busy = !!state.task;
    var input = h('input', { id: 'music-ranking-keyword', class: 'input grow', type: 'search',
      value: state.keyword, maxlength: '120', placeholder: state.defaultKeyword, disabled: busy,
      oninput: function () { state.keyword = input.value; state.edited = true; } });
    view.input = input;
    var form = h('form', { class: 'toolbar', onsubmit: function (event) {
      event.preventDefault();
      if (state.task) return;
      var keyword = input.value.trim() || state.defaultKeyword;
      if (!keyword || keyword.length > 120 || /[\x00-\x1f\x7f]/.test(keyword)) {
        state.message = '请输入 1～120 字的歌曲关键词。';
        state.warning = true;
        showNotice();
        input.focus();
        return;
      }
      state.keyword = keyword;
      start('search', { keyword: keyword, page: 1 });
    } }, h('label', { for: 'music-ranking-keyword' }, '歌曲关键词'), input,
      h('button', { class: 'btn primary', type: 'submit', disabled: busy }, '搜索'));
    var notice = h('div', { 'aria-live': 'polite', style: 'overflow-wrap:anywhere' });
    var jobHost = h('div', { style: 'margin-top:12px' });
    var searchCard = h('section', { class: 'card', 'aria-label': '搜索歌曲' }, form, notice, jobHost);
    var contents = [searchCard];
    view.notice = notice;

    var hideSearchResults = !!(state.outcome && Array.isArray(state.outcome.platforms)
      && state.outcome.platforms.length);
    if (state.search && !hideSearchResults) {
      var data = state.search.data;
      var songs = h('div', { class: 'list' });
      data.songs.forEach(function (song) {
        var selected = state.selected && state.selected.album_audio_id === song.album_audio_id;
        songs.appendChild(h('div', { class: 'row-card' },
          h('div', { class: 'row-main', style: 'overflow-wrap:anywhere' },
            h('div', { class: 'row-title' }, song.name),
            h('div', { class: 'row-meta' }, songMeta(song))),
          h('button', { class: 'btn' + (selected ? ' primary' : ''), type: 'button', disabled: busy,
            'aria-label': '查看 ' + song.name + ' 的榜单',
            onclick: function () { start('query', { album_audio_id: song.album_audio_id }, song); } },
          selected ? '重新查询' : '查看榜单')));
      });
      if (!data.songs.length) songs.appendChild(h('div', { class: 'muted small' }, '没有找到歌曲。'));
      contents.push(h('section', { class: 'card', 'aria-label': '歌曲搜索结果' },
        h('div', { class: 'toolbar' }, h('strong', null, '搜索结果'),
          h('span', { class: 'muted small' }, state.search.keyword)), songs,
        h('div', { class: 'pager', style: 'margin-top:12px' },
          h('button', { class: 'btn', type: 'button', disabled: busy || data.page <= 1,
            onclick: function () { start('search', { keyword: state.search.keyword, page: data.page - 1 }); } }, '上一页'),
          h('span', { class: 'small' }, '第 ' + data.page + ' 页 · 共 ' + data.total + ' 首'),
          h('button', { class: 'btn', type: 'button', disabled: busy || !data.has_more,
            onclick: function () { start('search', { keyword: state.search.keyword, page: data.page + 1 }); } }, '下一页'))));
    }

    if (state.selected) {
      var details = h('section', { class: 'card', 'aria-label': '歌曲榜单成就' },
        h('div', { class: 'row-title', style: 'overflow-wrap:anywhere' }, state.selected.name),
        h('div', { class: 'row-meta', style: 'overflow-wrap:anywhere;margin-bottom:12px' }, songMeta(state.selected)));
      if (state.outcome) {
        var outcome = state.outcome;
        var incomplete = outcome.details_status !== 'complete';
        if (outcome.summary) details.appendChild(h('div', { style: 'overflow-wrap:anywhere;margin-bottom:12px' }, outcome.summary));
        if (incomplete) details.appendChild(h('div', { class: 'error', role: 'status',
          style: 'overflow-wrap:anywhere;margin-bottom:12px' },
          '榜单明细' + (outcome.details_status === 'partial' ? '未完整读取：' : '读取失败：')
            + outcome.details_error.message));
        if (!outcome.platforms.length) {
          details.appendChild(h('div', { class: 'muted small' }, incomplete
            ? '概览未提供上榜平台；明细读取未完成，可重新查询。' : '平台暂未返回这首歌的榜单记录。'));
        }
        outcome.platforms.forEach(function (platform, index) {
          var open = state.expanded === index;
          var charts = Array.isArray(platform.charts) ? platform.charts : [];
          var metadata = [platform.times > 0 ? '上榜 ' + platform.times + ' 次' : '',
            platform.last_date ? '最近上榜 ' + platform.last_date : ''].filter(Boolean).join(' · ');
          var chartList = h('div', { id: 'music-ranking-charts-' + index, class: 'list' + (open ? '' : ' hidden'),
            style: 'margin-top:8px' });
          charts.forEach(function (chart) {
            var numbers = [chart.count > 0 ? '上榜 ' + chart.count + ' 次' : '',
              chart.best_rank > 0 ? '最高第 ' + chart.best_rank + ' 名' : ''].filter(Boolean).join(' · ');
            chartList.appendChild(h('div', { class: 'kv' },
              h('span', { style: 'min-width:0;overflow-wrap:anywhere' }, chart.name),
              h('span', { class: 'small muted', style: 'text-align:right' }, numbers || '成绩未提供')));
          });
          if (!charts.length) chartList.appendChild(h('div', { class: 'muted small' }, incomplete
            ? outcome.details_error.message + '。上榜概览已保留。' : '该平台未返回榜单明细。'));
          details.appendChild(h('div', { style: 'border-top:1px solid var(--border);padding:12px 0' },
            h('div', { class: 'row-card' },
              h('div', { class: 'row-main', style: 'overflow-wrap:anywhere' },
                h('div', { class: 'row-title' }, platform.name),
                h('div', { class: 'row-meta' }, metadata || '上榜信息未提供')),
              h('button', { class: 'btn', type: 'button', 'aria-expanded': String(open),
                'aria-controls': 'music-ranking-charts-' + index,
                onclick: function () { state.expanded = open ? -1 : index; render(); } },
              (open ? '收起明细' : '展开明细') + '（' + charts.length + '）')), chartList));
        });
        if (outcome.truncated && !incomplete) details.appendChild(h('div', { class: 'badge warn', role: 'status' }, '榜单记录较多，本次仅展示已读取的明细。'));
      } else {
        details.appendChild(h('div', { class: 'muted small' }, state.task && state.task.kind === 'query'
          ? '正在读取该版本的榜单成就…' : '尚未获得榜单结果，可重新查询。'));
      }
      contents.push(details);
    }

    view.root.replaceChildren.apply(view.root, contents);
    showNotice();
    if (state.task) attachTask(jobHost, state.task);
  }

  window.MusicRanking = { mount: mount };
})();
