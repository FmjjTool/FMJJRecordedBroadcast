(function () {
  'use strict';

  window.createMusicPlaybackControl = function (host, ctx) {
    var h = ctx.h, task = null, playbackId = '', objectUrl = '', disposed = false;
    var loading = false, cancelled = false, fetchController = null;
    var notice = h('div', { class: 'muted small', role: 'status', 'aria-live': 'polite' });
    var audio = h('audio', { controls: true, preload: 'metadata', 'aria-label': '歌曲播放器',
      style: 'width:100%;margin-top:8px', hidden: true });
    var stop = h('button', { class: 'btn', type: 'button', hidden: true, onclick: stopPlayback }, '停止播放');
    var reread = h('button', { class: 'btn', type: 'button', hidden: true, onclick: watch }, '重读播放任务');
    var jobHost = h('div');
    host.appendChild(h('div', { class: 'toolbar', style: 'margin-top:8px' }, notice, stop, reread));
    host.appendChild(audio); host.appendChild(jobHost);

    function busy(value) { loading = value; if (ctx.onBusy) ctx.onBusy(value); }
    function message(value, warning) {
      notice.className = warning ? 'error' : 'muted small';
      notice.textContent = value;
    }
    function release(id) {
      if (/^mp_[A-Za-z0-9_-]{32}$/.test(id || '')) {
        return ctx.post('/api/music-playback/release', { playback_id: id }).catch(function () {});
      }
      return Promise.resolve();
    }
    function clearAudio() {
      audio.pause(); audio.removeAttribute('src'); audio.load(); audio.hidden = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      objectUrl = '';
      if (playbackId) release(playbackId);
      playbackId = '';
    }
    function cancelTask(current) {
      current = current || task;
      if (current && current.id) {
        if (!current.cancelPromise) current.cancelPromise = ctx.post('/api/jobs/' + current.id + '/cancel', {});
        return current.cancelPromise;
      }
      return Promise.resolve();
    }
    function abandonTask(current) {
      if (!current || !current.id || current.cleanupStarted) return;
      current.cleanupStarted = true;
      current.watcher = (current.watcher || 0) + 1;
      // A completed job cannot be cancelled. Read its late result so a route
      // change cannot strand an otherwise unused in-memory audio handle.
      var controller = new AbortController(), deadline = Date.now() + 10000;
      var timer = setTimeout(function () { controller.abort(); }, 10000);
      function read() {
        if (!ctx.api || controller.signal.aborted || Date.now() >= deadline) return Promise.resolve();
        return ctx.api('/api/jobs/' + current.id, { signal: controller.signal }).then(function (job) {
          if (!job || job.id !== current.id || job.kind !== 'music_playback_prepare') return;
          if (['done', 'error', 'cancelled'].indexOf(job.status) >= 0) {
            return release(job.result && job.result.playback_id);
          }
          if (controller.signal.aborted || Date.now() >= deadline) return;
          return new Promise(function (resolve) { setTimeout(resolve, 500); }).then(read);
        }).catch(function () {});
      }
      Promise.race([cancelTask(current).catch(function () {}),
        new Promise(function (resolve) { setTimeout(resolve, 500); })])
        .then(read).finally(function () { clearTimeout(timer); });
    }
    function stopPlayback() {
      cancelled = true;
      if (fetchController) fetchController.abort();
      clearAudio();
      if (task) {
        var current = task;
        if (task.unknown) {
          message('播放请求未确认，为避免重复加载，当前页面已停止提交；请核对任务后刷新页面。', true);
          stop.hidden = true; return;
        }
        message('正在取消音频加载…');
        cancelTask(current).catch(function () {
          if (task !== current || disposed) return;
          message('取消请求未确认，请重读播放任务。', true); reread.hidden = false;
        });
      } else { busy(false); stop.hidden = true; message('播放已停止。'); }
    }
    function finish() { task = null; busy(false); reread.hidden = true; }
    function loadAudio(dto) {
      if (!dto || !/^mp_[A-Za-z0-9_-]{32}$/.test(dto.playback_id || '')
          || typeof dto.mime !== 'string' || !new RegExp('^audio/[a-z0-9.+-]+$').test(dto.mime)
          || typeof dto.is_preview !== 'boolean') {
        message('播放结果无法读取，请重新选择歌曲。', true); finish(); stop.hidden = true; return;
      }
      if (disposed || cancelled) { release(dto.playback_id); finish(); return; }
      playbackId = dto.playback_id;
      fetchController = new AbortController();
      message('正在载入播放器…');
      ctx.readBlob(playbackId, fetchController.signal).then(function (blob) {
        if (disposed || cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        audio.src = objectUrl; audio.hidden = false; stop.hidden = false;
        var label = (dto.name || '所选歌曲') + (dto.artist ? ' · ' + dto.artist : '')
          + (dto.is_preview ? ' · 试听片段' : '');
        message(label);
        audio.play().catch(function () {
          if (!disposed && !cancelled) message(label + ' · 点击播放器开始播放');
        });
      }).catch(function () {
        if (!disposed) message(cancelled ? '播放已停止。' : '音频载入失败，请重新播放。', !cancelled);
        clearAudio(); stop.hidden = true;
      }).finally(function () { fetchController = null; finish(); });
    }
    function watch() {
      if (disposed || !task || !task.id) return;
      var current = task, watcher = (task.watcher || 0) + 1; task.watcher = watcher;
      reread.hidden = true;
      ctx.watchJob(jobHost, task.id, function (job) {
        if (task !== current || current.watcher !== watcher) return;
        loadAudio(job.result);
      }, { cancelable: true, indeterminate: true, clearPollErrorOnSuccess: true,
        onSettled: function (job) {
          if (task !== current || current.watcher !== watcher || job.status === 'done') return;
          release(job.result && job.result.playback_id);
          message(job.status === 'cancelled' ? '音频加载已取消。' : '音频加载失败，请重新播放。', job.status !== 'cancelled');
          finish(); stop.hidden = true;
        },
        onPollError: function () {
          if (task !== current || current.watcher !== watcher || disposed) return;
          message('播放任务状态读取失败，可重读状态或取消。', true); reread.hidden = false;
        }
      });
    }
    function songPayload(row) {
      return { platform: row.platform, song_id: String(row.song_id || ''),
        name: row.name || row.title || '', artist: row.singer || row.artist || '',
        duration: Number.isFinite(Number(row.duration)) ? Math.max(0, Math.round(Number(row.duration) * 1000)) : 0,
        album_id: row.album_id || '', extra: row.download_meta || {}, mode: row.mode || '', url: row.url || '' };
    }
    function play(row) {
      if (disposed || loading || (ctx.isBusy && ctx.isBusy())) return;
      clearAudio(); cancelled = false; busy(true); stop.hidden = false; reread.hidden = true;
      message('正在准备音频…');
      var current = { id: '' }; task = current;
      ctx.post('/api/music-playback/prepare', { song: songPayload(row) }).then(function (result) {
        if (!result || !/^[0-9a-f]{12}$/.test(result.job || '')) throw new Error('invalid job');
        current.id = result.job;
        if (disposed) abandonTask(current);
        else {
          if (cancelled) cancelTask(current).catch(function () {});
          watch();
        }
      }).catch(function () {
        if (task !== current) return;
        current.unknown = true;
        message('播放请求未确认，为避免重复加载，当前页面已停止提交；请核对任务后刷新页面。', true);
        stop.hidden = true; reread.hidden = true;
      });
    }
    audio.addEventListener('error', function () {
      if (objectUrl && !disposed) message('浏览器无法播放该音频格式，请尝试其他歌曲或来源。', true);
    });
    var observer = new MutationObserver(function () {
      if (!host.isConnected && !disposed) {
        disposed = true; cancelled = true;
        if (fetchController) fetchController.abort();
        abandonTask(task); clearAudio(); observer.disconnect();
      }
    });
    observer.observe(document.documentElement, { childList: true, subtree: true });
    return { play: play, busy: function () { return loading; } };
  };
})();
