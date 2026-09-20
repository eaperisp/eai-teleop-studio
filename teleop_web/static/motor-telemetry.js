(() => {
  const byId = id => document.getElementById(id);
  let stream = null;
  let cursor = 0;
  let samples = [];
  let busy = false;
  let generation = 0;
  const charts = [
    ['motorTorqueChart', 'torque_nm', '#f3bc58', 1],
    ['motorVelocityChart', 'velocity_rad_s', '#36dfa5', 1],
    ['motorAngleChart', 'accumulated_angle_rad', '#5fd2ff', 180 / Math.PI],
  ];

  async function request(path, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 3000);
    try {
      const response = await fetch(path, {...options, cache: 'no-store', signal: controller.signal});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      return data;
    } finally { clearTimeout(timeout); }
  }

  function drawCharts() {
    for (const [id, field, color, multiplier] of charts) {
      const canvas = byId(id);
      const width = canvas.clientWidth;
      const height = canvas.clientHeight;
      if (!width || !height) continue;
      const ratio = window.devicePixelRatio || 1;
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(height * ratio);
      const ctx = canvas.getContext('2d');
      ctx.scale(ratio, ratio);
      const end = Date.now();
      const start = end - 60000;
      const points = samples.filter(s => s.timestamp_ms >= start);
      const values = points.map(s => s[field] * multiplier).filter(Number.isFinite);
      let low = Math.min(0, ...values), high = Math.max(0, ...values);
      const pad = Math.max((high - low) * 0.1, 0.1);
      low -= pad; high += pad;
      const left = 57, top = 14, bottom = height - 28, right = width - 12;
      const x = t => left + (t - start) / 60000 * (right - left);
      const y = v => bottom - (v - low) / (high - low) * (bottom - top);
      ctx.font = '11px sans-serif';
      ctx.lineWidth = 1;
      for (let i = 0; i <= 4; i++) {
        const value = low + (high - low) * i / 4;
        ctx.strokeStyle = '#24404c';
        ctx.beginPath(); ctx.moveTo(left, y(value)); ctx.lineTo(right, y(value)); ctx.stroke();
        ctx.fillStyle = '#a0b7c1'; ctx.textAlign = 'right';
        ctx.fillText(Math.abs(value) >= 10000 ? value.toExponential(1) : value.toFixed(1), left - 7, y(value) + 4);
      }
      ctx.textAlign = 'left'; ctx.fillText('-60 s', left, height - 8);
      ctx.textAlign = 'right'; ctx.fillText('0 s', right, height - 8);
      ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.beginPath();
      let previous = null;
      for (const point of points) {
        const value = point[field] * multiplier;
        if (!Number.isFinite(value) || (field === 'accumulated_angle_rad' && !point.angle_valid)) {
          previous = null; continue;
        }
        const px = x(point.timestamp_ms), py = y(value);
        if (!previous || point.segment !== previous.segment || point.timestamp_ms - previous.timestamp_ms > 500) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
        previous = point;
      }
      ctx.stroke();
      if (!points.length) {
        ctx.fillStyle = '#a0b7c1'; ctx.textAlign = 'center';
        ctx.fillText('暂无有效反馈', (left + right) / 2, height / 2);
      }
    }
  }

  function display(data) {
    const status = byId('motorTelemetryStatus');
    const labels = {offline: '未连接', waiting: '等待反馈', live: '实时反馈', stale: '反馈超时'};
    status.textContent = `${labels[data.status] || '未知状态'}${data.feedback_age_ms == null ? '' : ` · ${data.feedback_age_ms} ms`}`;
    status.dataset.live = String(data.valid);
    const latest = data.latest;
    byId('motorTelemetryTorque').textContent = data.valid && latest ? latest.torque_nm.toFixed(3) : '--';
    byId('motorTelemetryVelocity').textContent = data.valid && latest ? latest.velocity_rad_s.toFixed(3) : '--';
    byId('motorTelemetryAngle').textContent = data.valid && latest?.angle_valid ? (latest.accumulated_angle_rad * 180 / Math.PI).toFixed(1) : '--';
    const notes = [];
    if (data.error) notes.push(data.error);
    if (latest && !latest.angle_valid) notes.push('累计转角不完整：存在反馈中断');
    if (Object.keys(data.range_mismatch || {}).length) notes.push('控制配置与电机内部量程不一致，请核对控制参数');
    if (latest && ![0, 1].includes(latest.state_code)) notes.push(`电机故障码：0x${latest.state_code.toString(16).toUpperCase()}`);
    if (data.history_lost) notes.push('部分历史数据已超出缓存范围');
    byId('motorTelemetryNotice').textContent = notes.join('；');
    drawCharts();
  }

  async function poll() {
    if (busy || document.hidden || !byId('motorDebugView')?.classList.contains('active')) return;
    busy = true;
    const version = generation;
    try {
      let data = await request(`/api/motor/telemetry?after=${cursor}&limit=600`);
      if (version !== generation) return;
      if (stream !== data.stream_id) {
        stream = data.stream_id; cursor = 0; samples = [];
        data = await request('/api/motor/telemetry?after=0&limit=600');
        if (version !== generation) return;
        stream = data.stream_id;
      }
      samples.push(...data.samples);
      samples = samples.slice(-3000);
      cursor = data.next_sequence;
      display(data);
      if (data.has_more) setTimeout(poll, 0);
    } catch (error) {
      if (version !== generation) return;
      byId('motorTelemetryStatus').textContent = '数据接口不可用';
      byId('motorTelemetryStatus').dataset.live = 'false';
      for (const id of ['motorTelemetryTorque', 'motorTelemetryVelocity', 'motorTelemetryAngle']) byId(id).textContent = '--';
      byId('motorTelemetryNotice').textContent = error.message;
    } finally { busy = false; }
  }

  byId('motorTelemetryReset').addEventListener('click', async event => {
    if (!window.confirm('重新开始计量并清空内存曲线？不会移动电机，也不会设置电机零点。')) return;
    const button = event.currentTarget;
    button.disabled = true;
    generation++;
    try {
      const data = await request('/api/motor/telemetry/reset', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
      stream = data.stream_id; cursor = 0; samples = []; display(data);
    } catch (error) { byId('motorTelemetryNotice').textContent = error.message; }
    finally { button.disabled = false; }
  });

  byId('motorTelemetryExport').addEventListener('click', () => {
    const fields = ['sequence', 'timestamp_ms', 'torque_nm', 'velocity_rad_s', 'position_rad', 'accumulated_angle_rad', 'accumulated_turns', 'travel_angle_rad', 'angle_valid', 'segment', 'state_code'];
    const csv = [['stream_id', ...fields].join(','), ...samples.map(s => [stream, ...fields.map(key => s[key])].join(','))].join('\r\n');
    const url = URL.createObjectURL(new Blob([csv], {type: 'text/csv;charset=utf-8'}));
    const anchor = document.createElement('a');
    anchor.href = url; anchor.download = `motor-telemetry-${Date.now()}.csv`; anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  new ResizeObserver(drawCharts).observe(byId('motorDebugView'));
  setInterval(poll, 250);
  poll();
})();
