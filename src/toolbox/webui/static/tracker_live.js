(function () {
  'use strict';

  // Shared across tracker page renders so navigation keeps the running task reachable.
  var columns = [
    { key: 'start', label: '开播时间' },
    { key: 'end', label: '结束时间' },
    { key: 'dur', label: '时长(分钟)' },
    { key: 'title', label: '标题' },
    { key: 'room_id', label: '房间号' }
  ];

  var sessions = { media: { active: null, view: null }, music: { active: null, view: null } };

  window.createTrackerLiveHistory = function (host, helpers, options) {
    var session = sessions[options.kind];
    var h = helpers.h;
    var enabled = options.kind === 'media';
    var selected = '';
    var offset = 0;
    var limit = 50;
    var order = { order: 'start', asc: false };
    var weights = [];
    var request = 0;
    var loading = false;
    var localJob = null;
    var panel = h('div', { class: 'card tracker-live-panel',
      'aria-label': '抖音直播历史', style: 'margin:12px 0;min-width:0;scroll-margin-top:76px' });
    panel.hidden = true;
    var title = h('div', { class: 'row-title', style: 'min-width:0;overflow-wrap:anywhere' });
    var readButton = h('button', { class: 'btn', type: 'button' }, '刷新');
    var collectButton = h('button', { class: 'btn primary', type: 'button' }, '抓取直播历史');
    var closeButton = h('button', { class: 'btn', type: 'button' }, '关闭');
    var content = h('div', { style: 'min-width:0' });
    var feedback = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite' });
    var retryHost = h('div', { class: 'col-tools' });
    var allButton = enabled ? h('button', { class: 'btn', type: 'button',
      title: '抓取全部已配置抖音账号的直播场次，不受平台筛选影响' }, '抓取抖音直播历史') : null;
    panel.appendChild(h('div', { class: 'toolbar' }, title,
      h('span', { class: 'spacer' }), readButton, collectButton, closeButton));
    panel.appendChild(h('div', { class: 'muted small', style: 'margin-bottom:8px' },
      '仅直播场次，不含回放；抓取后合并至此账号的直播历史。取消需等待当前账号抓取结束，已完成部分保留。'));
    panel.appendChild(content);
    if (enabled) host.appendChild(panel);
    options.jobHost.before(feedback, retryHost);

    function sync() {
      var busy = !!session.active;
      if (allButton) allButton.disabled = busy || !(options.accounts || []).some(function (row) {
        return row.platform === 'douyin';
      });
      readButton.disabled = loading;
      collectButton.disabled = busy || !selected;
      options.onBusyChange(busy);
    }

    function failure(error) {
      var retry = h('button', { class: 'btn', type: 'button' }, '重试');
      retry.addEventListener('click', read);
      content.replaceChildren(h('div', { class: 'error', role: 'alert' },
        '读取直播历史失败：' + error.message + '。请重试。'), retry);
    }

    function read() {
      if (!selected) return;
      var serial = ++request;
      var name = selected;
      loading = true;
      sync();
      content.replaceChildren(h('div', { class: 'loading' }, '正在读取直播历史…'));
      helpers.api('/api/trackers/media/live-history?name=' + encodeURIComponent(name)
        + '&limit=' + limit + '&offset=' + offset
        + '&sort=' + encodeURIComponent(order.order)
        + '&direction=' + (order.order && order.asc ? 'asc' : 'desc'))
        .then(function (data) {
          if (serial !== request || name !== selected) return;
          loading = false;
          var total = Number(data.total || 0);
          if (total > 0 && offset >= total) {
            offset = Math.floor((total - 1) / limit) * limit;
            read();
            return;
          }
          render(data);
          sync();
        }).catch(function (error) {
          if (serial !== request || name !== selected) return;
          loading = false;
          failure(error);
          sync();
        });
    }

    function render(data) {
      content.replaceChildren();
      var rows = data.rows || [];
      var total = Number(data.total || 0);
      if (!rows.length) {
        content.appendChild(h('div', { class: 'empty' },
          '此账号还没有直播历史，点「抓取直播历史」开始。'));
        return;
      }
      var head = h('tr');
      columns.forEach(function (column) {
        var sorted = order.order === column.key;
        var button = h('button', { class: 'btn ghost mini', type: 'button',
          title: column.label + '：升序、降序、默认顺序',
          style: 'width:100%;padding:3px 0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:left' },
          column.label + (sorted ? (order.asc ? ' ↑' : ' ↓') : ''));
        button.addEventListener('click', function () {
          helpers.cycleSort(order, column.key);
          offset = 0;
          read();
        });
        head.appendChild(h('th', { 'aria-sort': sorted ? (order.asc ? 'ascending' : 'descending') : 'none',
          style: 'padding:4px' }, button));
      });
      var body = h('tbody');
      rows.forEach(function (row) {
        var tr = h('tr');
        columns.forEach(function (column) {
          var text = row[column.key] == null || row[column.key] === '' ? '—' : String(row[column.key]);
          tr.appendChild(h('td', { class: 'ellipsis', title: text }, text));
        });
        body.appendChild(tr);
      });
      var table = h('table', { class: 'db-table', style: 'width:100%;min-width:0;table-layout:fixed' },
        h('thead', null, head), body);
      var footer = h('div', { class: 'toolbar', style: 'margin-top:8px' });
      var page = Math.floor(offset / limit) + 1;
      var pages = Math.max(1, Math.ceil(total / limit));
      footer.appendChild(h('span', { class: 'muted small' },
        '共 ' + total.toLocaleString('zh-CN') + ' 场 · 第 ' + page + ' / ' + pages + ' 页'));
      [['首页', 0], ['上一页', Math.max(0, offset - limit)],
        ['下一页', offset + limit], ['末页', (pages - 1) * limit]].forEach(function (item, i) {
        var button = h('button', { class: 'btn mini', type: 'button',
          disabled: i < 2 ? offset === 0 : page >= pages }, item[0]);
        button.addEventListener('click', function () { offset = item[1]; read(); });
        footer.appendChild(button);
      });
      footer.appendChild(h('span', { class: 'spacer' }));
      content.appendChild(h('div', { class: 'table-wrap', style: 'min-width:0;overflow-x:hidden' }, table));
      content.appendChild(footer);
      helpers.columnTools(table, footer, columns, rows, weights);
    }

    function attachJob() {
      if (!session.active || !session.active.id || !options.jobHost.isConnected || localJob === session.active) return;
      var record = session.active;
      localJob = record;
      feedback.textContent = record.live
        ? '直播历史抓取中；取消需等待当前账号抓取结束，已完成部分保留。' : '';
      helpers.watchJob(options.jobHost, record.id, null, {
        cancelable: true, indeterminate: true, clearPollErrorOnSuccess: true,
        preserveCancelledProgress: true, preserveErrorProgress: true,
        onPollError: function (_error, retry) {
          if (session.active !== record) return;
          feedback.textContent = '读取任务状态失败，任务可能仍在运行。请重试读取状态。';
          var button = h('button', { class: 'btn', type: 'button' }, '重试读取任务状态');
          button.addEventListener('click', function () {
            retryHost.replaceChildren();
            feedback.textContent = record.live
              ? '正在重新读取状态；取消需等待当前账号抓取结束。' : '';
            retry();
          });
          retryHost.replaceChildren(button);
        },
        onSettled: function (job) {
          if (session.active !== record) return;
          session.active = null;
          var current = session.view;
          if (!current) return;
          current.settled(job, record);
        }
      });
    }

    function start(live, name, payload) {
      if (session.active) return;
      if (live && !window.confirm(name
        ? '抓取「' + name + '」的直播场次并合并保存到该账号直播历史？已保存记录会保留。'
        : '抓取全部已配置抖音账号的直播场次并分别合并保存？此操作不受当前平台筛选影响，已保存记录会保留。')) return;
      var record = { id: '', live: live, name: name || '' };
      session.active = record;
      feedback.textContent = live ? '正在准备抓取直播历史…' : '正在准备采集账号指标…';
      retryHost.replaceChildren();
      options.jobHost.replaceChildren(h('div', { class: 'progress is-indeterminate',
        role: 'progressbar', 'aria-label': '准备账号追踪任务' }, h('i', { style: 'width:35%' })));
      sync();
      helpers.post(live ? '/api/trackers/media/live-history/collect' : '/api/trackers/collect',
        live ? (name ? { name: name } : {}) : payload).then(function (result) {
          record.id = result.job;
          if (!record.id) throw new Error('未返回任务编号');
          if (session.view) session.view.attachJob();
        }).catch(function (error) {
          if (session.active !== record) return;
          session.active = null;
          if (session.view) session.view.startFailed(error, live);
        });
    }

    session.view = {
      attachJob: attachJob,
      settled: function (job, record) {
        feedback.textContent = record.live
          ? '抓取结果保存在各账号直播历史中；已完成部分保留，可刷新查看。' : '';
        retryHost.replaceChildren();
        sync();
        if (record.live && selected) read();
        if (!record.live && job.status === 'done' && options.jobHost.isConnected) options.onMetricsDone(job);
      },
      startFailed: function (error, live) {
        options.jobHost.replaceChildren();
        feedback.textContent = (live ? '开始抓取直播历史失败：' : '开始采集指标失败：')
          + error.message + '。请重试。';
        sync();
      }
    };
    readButton.addEventListener('click', read);
    collectButton.addEventListener('click', function () { start(true, selected); });
    closeButton.addEventListener('click', function () {
      selected = '';
      request++;
      loading = false;
      panel.hidden = true;
      content.replaceChildren();
      sync();
    });
    if (allButton) allButton.addEventListener('click', function () { start(true, ''); });
    sync();
    // The caller appends the hosts in this turn before resuming the watcher.
    Promise.resolve().then(attachJob);
    return {
      allButton: allButton,
      isBusy: function () { return !!session.active; },
      collectMetrics: function (payload) { start(false, '', payload); },
      makeButton: function (row) {
        if (!enabled || row.platform !== 'douyin') return null;
        var button = h('button', { class: 'btn mini', type: 'button' }, '直播历史');
        button.addEventListener('click', function () {
          selected = row.name;
          offset = 0;
          order = { order: 'start', asc: false };
          weights = [];
          title.textContent = selected + ' · 直播历史';
          panel.hidden = false;
          read();
          panel.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        });
        return button;
      }
    };
  };
}());
