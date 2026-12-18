// 相机管理: scan Orbbec cameras, assign roles, preview/save cam_config_server.yaml, restart capture service.
(() => {
  const view = document.getElementById('cameraManagerView');
  if (!view) return;
  const q = selector => view.querySelector(selector);
  const esc = value => String(value ?? '').replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
  const notify = (message, kind = 'error') => (typeof showNotice === 'function' ? showNotice(message, kind) : alert(message));
  const DEFAULT_SIZES = ['424x240', '640x480', '1280x720', '1920x1080'];
  const state = {scan: null, roles: {}, preview: null, saved: false, scanning: false, statusTimer: null};

  async function call(path, payload) {
    const response = await fetch(path, payload ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)} : {cache:'no-store'});
    const result = await response.json().catch(() => ({error:`请求失败 (${response.status})`}));
    if (!response.ok) throw new Error(result.error || `请求失败 (${response.status})`);
    return result;
  }

  const cameraBySerial = serial => (state.scan?.cameras || []).find(camera => camera.serial === serial);
  const roleOfSerial = serial => Object.keys(state.roles).find(role => state.roles[role]?.serial === serial) || '';
  const label = role => state.scan?.role_labels?.[role] || role;

  function colorFormats(camera) {
    if (camera?.color?.formats && Object.keys(camera.color.formats).length) return camera.color.formats;
    return {YUYV: DEFAULT_SIZES, MJPG: DEFAULT_SIZES};
  }

  function fitChoice(choice, camera) {
    const formats = colorFormats(camera);
    if (!formats[choice.fourcc]) choice.fourcc = formats.YUYV ? 'YUYV' : Object.keys(formats)[0];
    const sizes = formats[choice.fourcc] || [];
    if (!sizes.includes(choice.color_size)) choice.color_size = sizes.includes('640x480') ? '640x480' : sizes[0];
    const depthSizes = camera?.depth?.sizes;
    if (camera?.online && !camera.depth) choice.depth = false;
    if (depthSizes?.length && !depthSizes.includes(choice.depth_size)) choice.depth_size = depthSizes.includes('640x480') ? '640x480' : depthSizes[0];
    return choice;
  }

  function invalidatePreview() {
    state.preview = null;
    renderPreview();
  }

  function setBusy(reason) {
    const banner = q('#camBusy');
    banner.textContent = reason ? `⚠ ${reason}` : '';
    banner.classList.toggle('hidden', !reason);
    state.busy = reason || null;
    renderActions();
  }

  function renderInventory() {
    const cameras = state.scan?.cameras || [];
    const options = ['', ...(state.scan?.role_order || [])];
    q('#camInventory').innerHTML = cameras.length ? cameras.map(camera => {
      const formats = camera.color ? Object.entries(camera.color.formats).map(([fmt, sizes]) => `<div><b>${esc(fmt)}</b> ${esc(sizes.join(', '))}</div>`).join('') : '<span class="cam-muted">—</span>';
      const depth = camera.depth ? esc(camera.depth.sizes.join(', ')) : '<span class="cam-muted">—</span>';
      const speed = camera.online
        ? `<span class="cam-tag ${camera.usb2 ? 'warn' : 'ok'}">${esc(camera.usb_speed || '?')}${camera.usb2 ? ' · USB2' : ''}</span>`
        : '<span class="cam-tag off">离线（仅在当前配置中）</span>';
      const nodes = camera.color ? `彩色 ${esc(camera.color.path)} (${esc(camera.color.interface)}#${esc(camera.color.index)})` : '';
      const depthNode = camera.depth ? `<br>深度 ${esc(camera.depth.path)} (${esc(camera.depth.interface)}#${esc(camera.depth.index)})` : '';
      const current = roleOfSerial(camera.serial);
      return `<tr>
        <td><strong>${esc(camera.serial)}</strong><span class="subline">${esc(camera.name || '')}</span></td>
        <td>${speed}</td>
        <td class="cam-formats">${formats}</td>
        <td class="cam-formats">${depth}</td>
        <td class="cam-formats">${nodes}${depthNode}</td>
        <td><select data-serial="${esc(camera.serial)}">${options.map(role => `<option value="${role}" ${role === current ? 'selected' : ''}>${role ? esc(label(role)) : '未使用'}</option>`).join('')}</select></td>
      </tr>`;
    }).join('') : '<tr><td colspan="6" class="cam-muted">没有检测到 /dev/video* 相机节点</td></tr>';
    q('#camInventory').querySelectorAll('select[data-serial]').forEach(select => select.addEventListener('change', () => assign(select.dataset.serial, select.value)));
  }

  function assign(serial, role) {
    const previous = roleOfSerial(serial);
    if (previous) state.roles[previous] = {...state.roles[previous], serial: ''};
    if (role) {
      const base = state.roles[role] || {color_size:'640x480', fourcc:'YUYV', zmq:true, webrtc:true, depth:false, depth_size:'640x480'};
      state.roles[role] = fitChoice({...base, serial}, cameraBySerial(serial));
    }
    renderInventory();
    renderRoles();
    invalidatePreview();
  }

  function renderRoles() {
    const roles = state.scan?.role_order || [];
    const record = Object.fromEntries((state.preview?.record_streams || []).map(item => [item.name, item.record_colors.join(', ')]));
    q('#camRoles').innerHTML = roles.map(role => {
      const choice = state.roles[role];
      const ports = state.scan.ports[role];
      const portLine = `ZMQ ${ports.zmq_port} · WebRTC ${ports.webrtc_port} · RGBD ${ports.rgbd_zmq_port}`;
      if (!choice?.serial) {
        if (state.scan.roles?.[role]?.serial === 'UNKNOWN') {
          return `<div class="cam-role unused"><h3>${esc(label(role))}</h3><p class="cam-hint warn">尚未绑定序列号。请在上方选择实际设备，否则保存时将省略此角色。</p></div>`;
        }
        return `<div class="cam-role unused"><div class="cam-role-head"><h3>${esc(label(role))}</h3><span class="cam-tag off">未使用</span></div><p class="cam-muted">${portLine}</p><p class="cam-muted">在上方表格中把相机分配到此角色</p></div>`;
      }
      const camera = cameraBySerial(choice.serial);
      const formats = colorFormats(camera);
      const sizes = formats[choice.fourcc] || [];
      const depthSizes = camera?.depth?.sizes || DEFAULT_SIZES;
      const depthAvailable = !camera?.online || Boolean(camera.depth);
      const usb2Hint = camera?.usb2 && choice.fourcc === 'YUYV'
        ? '<p class="cam-hint warn">USB2 (480Mbps)：YUYV 最高 640x480，需要更高分辨率请选 MJPG</p>' : '';
      const camName = `${state.scan.role_labels[role]}_camera`;
      const recordLine = state.preview ? (record[camName] ? `录制为 <b>${esc(record[camName])}</b>` : '不录制') : '';
      return `<div class="cam-role" data-role="${role}">
        <div class="cam-role-head"><h3>${esc(label(role))}</h3><span class="cam-tag ${camera?.online ? 'ok' : 'off'}">${esc(choice.serial)}${camera?.online ? '' : ' · 离线'}</span></div>
        <p class="cam-muted">${portLine}${recordLine ? ` · ${recordLine}` : ''}</p>
        <div class="cam-role-grid">
          <label><span>彩色帧率 (FPS)</span><input type="number" min="1" step="1" data-field="color_fps" value="${esc(choice.color_fps ?? 30)}"></label>
          <label><span>深度帧率 (FPS)</span><input type="number" min="1" step="1" data-field="depth_fps" value="${esc(choice.depth_fps ?? 30)}" ${choice.depth ? '' : 'disabled'}></label>
          <label><span>彩色格式</span><select data-field="fourcc">${Object.keys(formats).map(fmt => `<option ${fmt === choice.fourcc ? 'selected' : ''}>${esc(fmt)}</option>`).join('')}</select></label>
          <label><span>彩色分辨率</span><select data-field="color_size">${sizes.map(size => `<option ${size === choice.color_size ? 'selected' : ''}>${esc(size)}</option>`).join('')}</select></label>
          <label><span>深度分辨率</span><select data-field="depth_size" ${choice.depth ? '' : 'disabled'}>${depthSizes.map(size => `<option ${size === choice.depth_size ? 'selected' : ''}>${esc(size)}</option>`).join('')}</select></label>
        </div>
        ${usb2Hint}
        <div class="cam-switches">
          <label title="ZMQ 开启的彩色流会被录制"><input type="checkbox" data-field="zmq" ${choice.zmq ? 'checked' : ''}> ZMQ（录制）</label>
          <label title="浏览器 / XR 预览"><input type="checkbox" data-field="webrtc" ${choice.webrtc ? 'checked' : ''}> WebRTC（预览）</label>
          <label title="${depthAvailable ? '深度流不会被录制' : '该相机没有 Z16 深度节点'}"><input type="checkbox" data-field="depth" ${choice.depth ? 'checked' : ''} ${depthAvailable ? '' : 'disabled'}> 深度 RGBD</label>
        </div>
      </div>`;
    }).join('');
    q('#camRoles').querySelectorAll('[data-role]').forEach(card => {
      const role = card.dataset.role;
      card.querySelectorAll('[data-field]').forEach(input => input.addEventListener('change', () => {
        const choice = state.roles[role];
        choice[input.dataset.field] = input.type === 'checkbox' ? input.checked :
          input.type === 'number' ? input.valueAsNumber : input.value;
        fitChoice(choice, cameraBySerial(choice.serial));
        renderRoles();
        invalidatePreview();
      }));
    });
  }

  function renderPreview() {
    const preview = state.preview;
    const messages = [];
    (preview?.errors || []).forEach(text => messages.push(`<li class="error">✖ ${esc(text)}</li>`));
    (preview?.warnings || []).forEach(text => messages.push(`<li class="warn">⚠ ${esc(text)}</li>`));
    q('#camMessages').innerHTML = messages.join('');
    q('#camPreviewBody').classList.toggle('hidden', !preview);
    if (preview) {
      q('#camRecord').innerHTML = preview.record_streams.length
        ? preview.record_streams.map(item => `<span class="cam-tag ok">${esc(item.record_colors.join(', '))} ← ${esc(item.name)} (${esc(item.serial)})</span>`).join(' ')
        : '<span class="cam-tag warn">不会录制任何彩色图像</span>';
      q('#camCommand').textContent = preview.command;
      q('#camYaml').textContent = preview.yaml;
      q('#camCurrentYaml').textContent = preview.current_yaml || '(文件不存在)';
      q('#camChanged').textContent = preview.changed ? '与当前文件不同' : '与当前文件相同';
      q('#camLog').textContent = (preview.log || []).join('\n');
    }
    renderActions();
  }

  function renderActions() {
    const canSave = Boolean(state.preview && !state.preview.errors.length && state.preview.changed && !state.busy);
    q('#camSaveButton').disabled = !canSave;
    const confirmed = q('#camRestartConfirm').checked;
    q('#camRestartButton').disabled = Boolean(state.busy) || !confirmed;
    q('#camSavedHint').classList.toggle('hidden', !state.saved);
  }

  function renderService(service) {
    if (!service) return;
    const active = service.active === 'active';
    q('#camService').innerHTML = `<span class="cam-tag ${active ? 'ok' : 'warn'}">${esc(service.name)}: ${esc(service.active)}${service.sub ? ` / ${esc(service.sub)}` : ''}</span> <span class="cam-muted">${esc(service.since || '')}</span>`;
  }

  function renderStatus(status) {
    renderService(status.service);
    setBusy(status.busy);
    const preview = status.preview || {};
    const rows = (preview.cameras || []).map(camera => {
      const webrtc = camera.enable_webrtc
        ? (camera.webrtc_ready ? `<span class="cam-tag ok">就绪</span> <a href="${esc(camera.url)}" target="_blank" rel="noopener">打开</a>` : `<span class="cam-tag warn">${esc(camera.webrtc_error || '不可用')}</span>`)
        : '<span class="cam-muted">关闭</span>';
      const shape = Array.isArray(camera.image_shape) ? `${camera.image_shape[1]}x${camera.image_shape[0]}` : '—';
      return `<tr><td><strong>${esc(camera.name)}</strong><span class="subline">${esc(camera.serial_number || '')}</span></td><td>${esc(shape)}</td>
        <td>${camera.enable_zmq ? `${esc(camera.zmq_port)} · <b>${esc(camera.record_colors.join(', '))}</b>` : '<span class="cam-muted">不录制</span>'}</td><td>${webrtc}</td></tr>`;
    }).join('');
    q('#camStatusRows').innerHTML = rows || `<tr><td colspan="4" class="cam-muted">${esc(preview.error || '图像服务未返回相机')}</td></tr>`;
    q('#camStatusWarning').textContent = preview.warning || '';
  }

  async function refreshStatus() {
    try {
      renderStatus(await call('/api/cameras/status'));
    } catch (error) {
      q('#camStatusRows').innerHTML = `<tr><td colspan="4" class="cam-muted">${esc(error.message)}</td></tr>`;
    }
  }

  async function scan() {
    if (state.scanning) return;
    state.scanning = true;
    q('#camScanButton').disabled = true;
    q('#camScanButton').textContent = '扫描中...';
    try {
      const data = await call('/api/cameras/scan');
      state.scan = data;
      state.roles = {};
      Object.entries(data.roles || {}).forEach(([role, choice]) => {
        const camera = cameraBySerial(choice.serial);
        // Placeholders like serial UNKNOWN never match a device; leave the role unused.
        if (!camera) return;
        state.roles[role] = fitChoice({...choice}, camera);
      });
      q('#camConfigPath').textContent = data.config_path;
      q('#camManualCommand').textContent = data.restart_command;
      renderService(data.service);
      setBusy(data.busy);
      renderInventory();
      renderRoles();
      invalidatePreview();
    } catch (error) {
      notify(`扫描失败: ${error.message}`);
    } finally {
      state.scanning = false;
      q('#camScanButton').disabled = false;
      q('#camScanButton').textContent = '重新扫描';
    }
  }

  function payloadRoles() {
    return Object.fromEntries(Object.entries(state.roles).filter(([, choice]) => choice?.serial));
  }

  async function preview() {
    try {
      state.preview = await call('/api/cameras/preview', {roles: payloadRoles()});
      setBusy(state.preview.busy);
      renderRoles();
      renderPreview();
    } catch (error) {
      state.preview = null;
      renderPreview();
      notify(error.message);
    }
  }

  async function save() {
    if (!state.preview) return;
    if (!confirm(`将备份并覆盖 ${state.scan.config_path}。\n保存后需要重启相机服务才会生效。确认保存？`)) return;
    try {
      const result = await call('/api/cameras/save', {roles: payloadRoles(), yaml: state.preview.yaml});
      state.saved = true;
      q('#camSavedHint').textContent = `已保存，备份: ${result.backup || '(原文件不存在)'}。需要重启相机服务后生效。`;
      notify('相机配置已保存', 'success');
      await preview();
    } catch (error) {
      notify(error.message);
    }
  }

  async function restart() {
    if (!q('#camRestartConfirm').checked) return;
    if (!confirm('现在重启 teleimager-camera-capture.service？\n所有相机流（录制、WebRTC 预览以及其它使用相机的程序）会中断几秒。')) return;
    const button = q('#camRestartButton');
    button.disabled = true;
    button.textContent = '重启中...';
    q('#camRestartResult').textContent = '';
    try {
      const result = await call('/api/cameras/restart', {confirm: true});
      renderService(result.service);
      const steps = (result.steps || []).map(step => `$ ${step.command}  → ${step.returncode}${step.output ? `\n${step.output}` : ''}`).join('\n');
      if (result.success) {
        state.saved = false;
        q('#camRestartResult').textContent = steps;
        notify('相机服务已重启，正在读取相机状态', 'success');
        let tries = 0;
        clearInterval(state.statusTimer);
        state.statusTimer = setInterval(() => {
          tries += 1;
          refreshStatus();
          if (tries >= 6) clearInterval(state.statusTimer);
        }, 3000);
      } else {
        q('#camRestartResult').textContent = `${result.error}\n请手动执行: ${result.manual_command}\n${steps}`;
        notify(result.error);
      }
    } catch (error) {
      notify(error.message);
    } finally {
      q('#camRestartConfirm').checked = false;
      button.textContent = '重启相机服务';
      renderActions();
    }
  }

  q('#camScanButton').addEventListener('click', scan);
  q('#camPreviewButton').addEventListener('click', preview);
  q('#camSaveButton').addEventListener('click', save);
  q('#camRestartConfirm').addEventListener('change', renderActions);
  q('#camRestartButton').addEventListener('click', restart);
  q('#camStatusButton').addEventListener('click', refreshStatus);
  q('#camCopyCommand').addEventListener('click', () => navigator.clipboard?.writeText(q('#camManualCommand').textContent).then(() => notify('已复制', 'success')));

  function onShow() {
    if (!state.scan) scan();
    refreshStatus();
  }
  document.querySelectorAll('[data-view="cameraManager"]').forEach(button => button.addEventListener('click', onShow));
  if (view.classList.contains('active') || localStorage.getItem('teleop.activeView') === 'cameraManager') onShow();
})();
