(function () {
  'use strict';
  var activity = { busy: false, job: '', view: null, uncertain: false, watch: 0 };
  window.SystemBackup = {
    mount: function (host, ctx) {
      var h = ctx.h, disposed = false;
      var button = h('button', { class: 'btn primary', type: 'button' }, '下载公共设置备份');
      var status = h('div', { class: 'small', role: 'status', style: 'margin-top:8px' });
      var jobs = h('div', { style: 'margin-top:8px' });
      host.appendChild(h('div', { class: 'card', style: 'margin-bottom:12px;min-width:0' },
        h('div', { class: 'row-title' }, '备份与恢复'),
        h('div', { class: 'toolbar', style: 'margin-top:8px' }, button),
        h('div', { class: 'muted small', style: 'margin-top:6px;overflow-wrap:anywhere' },
          '仅备份受支持的公共设置。含非空目录或程序路径的设置暂不支持；恢复及资产备份尚未接入。'), status, jobs));
      function current() { return !disposed && host.isConnected; }
      function sync() {
        button.disabled = activity.busy;
        if (activity.uncertain) status.textContent = '提交结果未核实，请先在任务列表核对，勿重复提交。';
      }
      function attach() {
        if (!current() || !activity.job) return;
        var expectedJob = activity.job, expectedWatch = ++activity.watch;
        ctx.watchJob(jobs, expectedJob, null, { cancelable: true, indeterminate: true,
          clearPollErrorOnSuccess: true,
          onSettled: function (job) {
            if (activity.job !== expectedJob || activity.watch !== expectedWatch) return;
            activity.busy = false;
            if (!current()) { if (activity.view) activity.view.settled(job); return; }
            settled(job);
          },
          onPollError: function () {
            if (!current() || activity.job !== expectedJob || activity.watch !== expectedWatch) return;
            status.replaceChildren('任务状态读取失败；不会重复提交。',
              h('button', { class: 'btn mini', type: 'button', onclick: attach }, '重新读取任务'));
          }
        });
      }
      function settled(job) {
            sync();
            status.textContent = job.status === 'done'
              ? '公共设置备份已生成，请在任务结果下载。'
              : job.status === 'cancelled' ? '已取消，未提供下载。'
              : '公共设置备份失败，请核对设置后重试。';
      }
      activity.view = { attach: attach, settled: settled, sync: sync };
      button.addEventListener('click', function () {
        if (!current() || activity.busy) return;
        activity.busy = true; activity.uncertain = false; activity.job = '';
        activity.watch += 1; jobs.replaceChildren(); sync();
        status.textContent = '正在提交公共设置备份任务。';
        ctx.post('/api/system/backup/config/export', {}).then(function (result) {
          if (!result || typeof result.job !== 'string' || !/^[a-f0-9]{12}$/.test(result.job)) {
            throw new Error('invalid job');
          }
          activity.job = result.job;
          if (current()) { status.textContent = '进行中，可在任务中取消。'; attach(); }
          else if (activity.view) activity.view.attach();
        }).catch(function () {
          activity.uncertain = true;
          if (current()) sync();
          else if (activity.view) activity.view.sync();
          // An ambiguous POST can have created a task. Keep the control locked
          // rather than automatically resubmitting an unknown operation.
        });
      });
      sync();
      if (activity.job) attach();
      return { dispose: function () { disposed = true; if (activity.view && activity.view.attach === attach) activity.view = null; } };
    }
  };
}());
