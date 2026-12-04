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
      if (id) ctx.post('/api/music-playback/release', { playback_id: id }).catch(function () {});
    }
    function clearAudio() {
      audio.pause(); audio.removeAttribute('src'); audio.load(); audio.hidden = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      objectUrl = '';
      if (playbackId) release(playbackId);
      playbackId = '';
    }
    function cancelTask() {
      if (task && task.id) return ctx.post('/api/jobs/' + task.id + '/cancel', {});
      return Promise.resolve();
    }
    function stopPlayback() {
      cancelled = true;
      if (fetchController) fetchController.abort();
      clearAudio();
      if (task) {
        message('正在取消音频加载…');
        cancelTask().catch(function () { message('取消请求未确认，请重读播放任务。', true); reread.hidden = false; });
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
        if (disposed || cancelled) cancelTask().catch(function () {});
        if (!disposed) watch();
      }).catch(function () {
        if (task !== current) return;
        message('播放请求未确认，请稍后重新播放。', true); finish(); stop.hidden = true;
      });
    }
    audio.addEventListener('error', function () {
      if (objectUrl && !disposed) message('浏览器无法播放该音频格式，请尝试其他歌曲或来源。', true);
    });
    var observer = new MutationObserver(function () {
      if (!host.isConnected && !disposed) {
        disposed = true; cancelled = true;
        if (fetchController) fetchController.abort();
        cancelTask().catch(function () {}); clearAudio(); observer.disconnect();
      }
    });
    observer.observe(document.documentElement, { childList: true, subtree: true });
    return { play: play, busy: function () { return loading; } };
  };
})();
