// H2 video is independent of the teleoperation process. Never request local media.
(() => {
  const view = document.getElementById('sceneView');
  const q = selector => view.querySelector(selector);
  const cards = new Map();
  const specs = Object.fromEntries([...view.querySelectorAll('[data-spec]')].map(el => [el.dataset.spec, el]));
  const selection = 'teleop.h2.scene.camera';
  const layout = 'teleop.h2.scene.layout';
  let selected = localStorage.getItem(selection);
  let multi = localStorage.getItem(layout) === 'multi';
  let cameras = [], request, timer;
  const visible = () => view.classList.contains('active') && !document.hidden;
  const number = (value, unit, digits = 0) => Number.isFinite(value) ? value.toFixed(digits) + unit : '—';
  const fps = value => number(value, ' FPS', 1);
  const percent = value => number(value, '%', 1);
  const size = (w, h) => w && h ? w + ' × ' + h : '—';
  const label = c => c.label + (c.label.endsWith('相机') ? '' : '相机');
  const delay = (ms, signal) => new Promise(resolve => {
    const done = () => {
      signal.removeEventListener('abort', done);
      clearTimeout(id);
      resolve();
    };
    const id = setTimeout(done, ms);
    signal.addEventListener('abort', done, {once: true});
  });

  function showParams(c, stats = {}) {
    const types = {monocular: '单目', binocular: '双目', depth: '深度'};
    const imaging = c.depth ? '深度 · 彩色与深度' : types[c.imaging] || c.imaging;
    const fields = {
      position: c.label, imaging, model: c.model || '未上报', serial: c.serial || '未绑定',
      resolution: size(c.shape?.[1], c.shape?.[0]), fps: number(c.fps, ' FPS'),
      driver: ({opencv: 'OpenCV', realsense: 'RealSense', uvc: 'UVC'})[c.driver] || c.driver,
      format: c.format, source: stats.transport ? stats.transport + ' · 盒子' : '—',
      received: fps(stats.received), mbps: number(stats.mbps, ' Mb/s', 2),
      rtt: number(stats.rtt, ' ms'), dropped: percent(stats.dropped), lost: percent(stats.lost),
    };
    for (const [field, value] of Object.entries(fields)) specs[field].textContent = value || '—';
  }

  function update(card, status, message, stats = {}) {
    const {camera, el} = card;
    card.stats = stats;
    const tag = el.querySelector('.scene-status');
    tag.textContent = status;
    tag.dataset.state = message ? 'waiting' : 'live';
    const placeholder = el.querySelector('.scene-placeholder');
    placeholder.hidden = !message;
    placeholder.textContent = message;
    card.metrics.size.textContent = size(stats.width, stats.height);
    card.metrics.source.textContent = fps(camera.source_fps);
    card.metrics.received.textContent = fps(stats.received);
    card.metrics.mbps.textContent = number(stats.mbps, ' Mb/s', 2);
    card.metrics.lost.textContent = percent(stats.lost);
    card.metrics.playing.textContent = fps(stats.playing);
    card.metrics.rtt.textContent = number(stats.rtt, ' ms');
    card.metrics.dropped.textContent = percent(stats.dropped);
    if (camera.name === selected && !q('.scene-params').hidden) showParams(camera, stats);
  }

  // This endpoint sends only single JPEG parts with Content-Length. Keep one pending
  // frame during decode instead of buffering a backlog on a slow browser.
  async function receiveJpeg(card, url, signal) {
    const response = await fetch(url + '/mjpeg', {signal, cache: 'no-store'});
    if (!response.ok || !response.body) throw new Error('未收到 ZMQ 彩色帧');
    const reader = response.body.getReader();
    const canvas = document.createElement('canvas');
    canvas.className = 'scene-image';
    canvas.setAttribute('aria-label', label(card.camera) + '现场画面');
    card.image.after(canvas);
    const ctx = canvas.getContext('2d');
    const decoder = new TextDecoder();
    let closed = false, pending, decoding = false, count = 0, shown = 0, bytes = 0, last = performance.now();
    let metrics = {transport: 'ZMQ / JPEG'};
    async function paint() {
      if (decoding) return;
      decoding = true;
      try {
        while (pending && !closed && !signal.aborted) {
          const part = pending;
          pending = null;
          const bitmap = await createImageBitmap(new Blob([part], {type: 'image/jpeg'}));
          try {
            if (closed || signal.aborted) return;
            if (canvas.width !== bitmap.width || canvas.height !== bitmap.height) {
              canvas.width = bitmap.width;
              canvas.height = bitmap.height;
            }
            ctx.drawImage(bitmap, 0, 0);
          } finally { bitmap.close(); }
          shown++;
          const now = performance.now();
          const sample = now - last >= 1000;
          if (sample) {
            const seconds = (now - last) / 1000;
            metrics = {...metrics, received: count / seconds, playing: shown / seconds, mbps: bytes * 8 / 1e6 / seconds};
            last = now;
            shown = count = bytes = 0;
          }
          if (!metrics.width || sample) {
            metrics.width = canvas.width;
            metrics.height = canvas.height;
            update(card, 'ZMQ / JPEG', '', metrics);
          }
        }
      } catch {
        await reader.cancel().catch(() => {});
      } finally { decoding = false; }
    }
    let buffer = new Uint8Array(0), length = 0;
    try {
      while (!signal.aborted) {
        const {done, value} = await reader.read();
        if (done) break;
        const data = new Uint8Array(buffer.length + value.length);
        data.set(buffer);
        data.set(value, buffer.length);
        buffer = data;
        while (buffer.length) {
          if (!length) {
            const header = decoder.decode(buffer.subarray(0, 512));
            const end = header.indexOf('\r\n\r\n');
            if (end === -1 && buffer.length < 512) break;
            const match = /Content-Length: (\d+)/i.exec(header.slice(0, end));
            length = Number(match?.[1]);
            if (end < 0 || !length || length > 16 * 1024 * 1024) throw new Error('视频帧格式异常');
            buffer = buffer.subarray(end + 4);
          }
          if (buffer.length < length) break;
          pending = buffer.subarray(0, length);
          buffer = buffer.subarray(length);
          count++;
          bytes += length;
          length = 0;
          paint();
        }
      }
      if (!signal.aborted) throw new Error('彩色流已中断');
    } finally {
      closed = true;
      canvas.remove();
      await reader.cancel().catch(() => {});
    }
  }

  async function stream(card) {
    const {camera, image, controller: {signal}} = card;
    const url = '/api/scene/' + encodeURIComponent(camera.name);
    let retry = false;
    while (!signal.aborted) {
      let error;
      let played = false;
      if (camera.webrtc_ready) {
        update(card, '连接中', '正在连接 WebRTC…');
        try {
          await LiveVideo.receive(image, url, camera.codec, signal, stats => {
            played = true;
            if (!signal.aborted) update(card, 'WebRTC' + (stats.codec ? ' · ' + stats.codec : ''), '', stats);
          });
        } catch (e) { error = e; }
        // A brief stall on Wi-Fi should not switch a playing H.264 stream to
        // full-size JPEGs, which demand considerably more bandwidth.
        if (played && !signal.aborted) {
          retry = true;
          update(card, '重连中', '画面中断，正在恢复 WebRTC…');
          await delay(500, signal);
          continue;
        }
        if (retry && !signal.aborted) {
          retry = false;
          await delay(1000, signal);
          continue;
        }
      }
      if (!signal.aborted && camera.zmq_port) {
        update(card, '连接中', error ? 'WebRTC 暂不可用，正在切换到 ZMQ…' : '正在连接 ZMQ…');
        try { await receiveJpeg(card, url, signal); } catch (e) { error = e; }
      }
      if (signal.aborted) return;
      update(card, '重连中', (error?.message || '视频已断开') + '，即将重试');
      await delay(3000, signal);
    }
  }

  function createCard(camera, key) {
    const el = q('#scene-feed-template').content.firstElementChild.cloneNode(true);
    const image = el.querySelector('img');
    image.alt = label(camera) + '现场画面';
    const metrics = Object.fromEntries([...el.querySelectorAll('[data-metric]')].map(x => [x.dataset.metric, x]));
    const card = {el, camera, key, metrics, image, controller: new AbortController()};
    const name = el.querySelector('.scene-name');
    name.textContent = label(camera);
    name.title = '切换至单路预览';
    name.onclick = () => choose(camera.name, false);
    const viewport = el.querySelector('.scene-viewport');
    el.querySelector('.scene-fullscreen').onclick = async () => {
      try {
        if (document.fullscreenElement) await document.exitFullscreen();
        else await viewport.requestFullscreen();
      } catch { q('#scene-feedback').textContent = '浏览器未允许全屏'; }
    };
    q('#scene-camera').append(el);
    cards.set(camera.name, card);
    if (camera.online) stream(card);
    else update(card, '离线', camera.serial ? '暂未收到画面，正在等待相机恢复' : '尚未检测到画面，请在 H2 相机管理中检查绑定');
  }

  function removeCard(name) {
    const card = cards.get(name);
    card.controller.abort();
    card.el.remove();
    cards.delete(name);
  }
  function clearCards() { for (const name of cards.keys()) removeCard(name); }

  function choose(name, multiple) {
    selected = name;
    multi = multiple;
    localStorage.setItem(selection, name);
    localStorage.setItem(layout, multi ? 'multi' : 'single');
    render();
  }

  function render() {
    if (!cameras.length || !visible()) return;
    const all = multi && cameras.length > 1;
    const main = q('#scene-layout');
    main.hidden = false;
    main.classList.toggle('multiple', all);
    q('#scene-empty').hidden = true;
    q('.scene-params').hidden = all;
    q('#scene-grid-title').hidden = !all;
    q('#scene-select').hidden = q('.scene-picker label').hidden = all;
    q('#scene-select').value = selected;
    q('#scene-multi').disabled = cameras.length < 2;
    q('#scene-multi').setAttribute('aria-pressed', String(all));
    q('#scene-single').setAttribute('aria-pressed', String(!all));
    const online = cameras.filter(c => c.online).length;
    q('#scene-count').textContent = online + ' / ' + cameras.length + ' 在线';
    q('#scene-count').classList.toggle('all', online === cameras.length);
    const active = all ? cameras : cameras.filter(c => c.name === selected);
    for (const name of cards.keys()) if (!active.some(c => c.name === name)) removeCard(name);
    q('#scene-camera').classList.toggle('many', active.length > 2);
    active.forEach((camera, i) => {
      // A rate sample and a layout change must never trigger another ICE negotiation.
      const {source_fps, ...identity} = camera;
      const key = JSON.stringify(identity);
      if (cards.has(camera.name) && cards.get(camera.name).key !== key) removeCard(camera.name);
      if (!cards.has(camera.name)) createCard(camera, key);
      const card = cards.get(camera.name);
      card.camera = camera;
      card.metrics.source.textContent = fps(source_fps);
      card.el.style.order = i;
    });
    if (!all) showParams(active[0], cards.get(selected).stats);
  }

  function empty(message, help, action = true) {
    clearCards();
    cameras = [];
    q('#scene-layout').hidden = true;
    q('#scene-empty').hidden = false;
    q('#scene-message').textContent = message;
    q('#scene-help').textContent = help;
    q('#scene-empty button').hidden = !action;
    q('#scene-multi').disabled = true;
  }

  async function detect(force = false) {
    clearTimeout(timer);
    request?.abort();
    if (!visible()) return;
    const controller = request = new AbortController();
    const refresh = q('#scene-refresh');
    if (force || !cameras.length) {
      refresh.disabled = true;
      q('#scene-feedback').textContent = '正在检测…';
    }
    try {
      const res = await fetch('/api/scene/cameras' + (force ? '?refresh=1' : ''), {
        signal: controller.signal, cache: 'no-store',
      });
      const info = await res.json();
      if (!res.ok) throw new Error(info.error || '无法读取相机列表');
      if (controller.signal.aborted || !visible()) return;
      cameras = info.cameras || [];
      if (!cameras.length) {
        empty('没有可预览的相机', '请在 H2 相机管理中开启 WebRTC 或 ZMQ 彩色流。');
        return;
      }
      if (!cameras.some(c => c.name === selected)) selected = (cameras.find(c => c.online) || cameras[0]).name;
      const select = q('#scene-select');
      const options = cameras.map(c => new Option(label(c) + (c.online ? '' : ' · 离线'), c.name));
      const optionKey = JSON.stringify(cameras.map(({name, label, online}) => [name, label, online]));
      if (optionKey !== select.dataset.key) {
        select.replaceChildren(...options);
        select.dataset.key = optionKey;
      }
      if (force) clearCards();
      render();
      q('#scene-feedback').textContent = force ? '检测完成' : '';
    } catch (err) {
      if (!controller.signal.aborted) empty('暂时无法获取现场画面', err.message);
    } finally {
      if (request === controller) {
        refresh.disabled = false;
        if (!cameras.length) q('#scene-feedback').textContent = '';
        if (visible()) timer = setTimeout(detect, 8000);
      }
    }
  }

  function stop() {
    clearTimeout(timer);
    request?.abort();
    clearCards();
  }
  function sync() {
    stop();
    if (visible()) detect();
  }
  q('#scene-refresh').onclick = () => detect(true);
  q('#scene-select').onchange = event => choose(event.target.value, false);
  q('#scene-single').onclick = () => { if (cameras.length) choose(selected, false); };
  q('#scene-multi').onclick = () => choose(selected, true);
  for (const button of view.querySelectorAll('[data-manage-cameras]')) {
    button.onclick = () => document.querySelector('.sidebar [data-view="cameraManager"]').click();
  }
  document.addEventListener('teleop:view', sync);
  document.addEventListener('visibilitychange', sync);
  window.addEventListener('pagehide', stop);
  window.addEventListener('pageshow', event => { if (event.persisted) sync(); });
  sync();
})();
