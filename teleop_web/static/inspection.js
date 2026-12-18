(() => {
  'use strict';
  const root = document.getElementById('inspectionView');
  const el = id => root.querySelector('#ix-' + id);
  const field = (key, label, value, min, max, step = 1) => `<label>${label}<input type="number" id="ix-${key}" value="${value}" min="${min}" max="${max}" step="${step}" required></label>`;
  root.innerHTML = `
    <header class="page-title">
      <div><h1>声纹与云台</h1><p>H2 现场调试 · 仅在连接后读取设备数据</p></div>
      <div class="ix-tabs" role="group" aria-label="选择设备">
        <button id="ix-acoustic" aria-pressed="true">声纹局放</button>
        <button id="ix-gimbal" aria-pressed="false">双光云台</button>
      </div>
    </header>
    <div class="ix-layout">
      <div class="ix-block">
        <div class="ix-top ix-row"><strong id="ix-name"></strong><span id="ix-state" class="ix-badge" role="status"></span></div>
        <div class="ix-screen">
          <img id="ix-image" alt="设备实时画面" hidden>
          <div id="ix-empty" class="ix-empty">
            <svg viewBox="0 0 72 72" fill="none" stroke="currentColor" stroke-linecap="round" stroke-width="2.4" aria-hidden="true">
              <circle cx="36" cy="36" r="34" opacity=".18"/><circle cx="36" cy="36" r="27" opacity=".4"/>
              <path id="ix-symbol" d="M17 34v4m6-9v14m6-20v26m7-32v38m7-30v22m6-16v10m6-7v4"/>
            </svg>
            <strong id="ix-placeholder"></strong><span id="ix-help"></span>
          </div>
        </div>
        <dl class="ix-facts">${[0,1,2,3].map(i => `<div><dt id="ix-key${i}"></dt><dd id="ix-val${i}">—</dd></div>`).join('')}</dl>
        <div id="ix-prpd" class="ix-prpd ix-split">
          <div class="ix-row"><strong>PRPD 相位图谱</strong><small id="ix-samples">等待采集</small></div>
          <canvas id="ix-chart" width="950" height="220" aria-label="局放相位与声压散点图"></canvas>
        </div>
        <div class="ix-output"><p id="ix-detail"></p><button class="plain" id="ix-save" disabled>保存当前帧与读数</button></div>
      </div>
      <aside class="ix-block ix-aside">
        <div class="ix-row"><h2 id="ix-heading">采集参数</h2><small id="ix-source"></small></div>
        <fieldset id="ix-band">
          <div class="ix-form">
            ${field('low','频率下限 / kHz',20,2,100,.1)}${field('high','频率上限 / kHz',50,2,100,.1)}
            ${field('range','动态范围 / dB',6,3,12,.5)}
            <label>工频 / Hz<select id="ix-mains"><option>50</option><option>60</option></select></label>
          </div>
          <p>频带可设为 2–100 kHz。修改参数前请停止采集。</p>
        </fieldset>
        <dl class="ix-desc" id="ix-info"></dl>
        <button class="primary" id="ix-connect">开始采集</button>
        <p id="ix-error" class="ix-warning" role="alert" hidden></p>
        <div id="ix-options" hidden>
          <fieldset id="ix-motion">
            <div class="ix-form">
              <label>图像模式<select id="ix-mode"><option value="visible">可见光</option><option value="thermal">红外</option><option value="split">分屏</option></select></label>
              <button class="plain" style="align-self:end" id="ix-switch">应用模式</button>
              ${field('pitch','俯仰角 / °',0,-90,30,.1)}${field('yaw','偏航角 / °',0,-120,120,.1)}
            </div>
            <button class="plain" id="ix-aim">调整云台角度</button>
            <p id="ix-position" role="status"></p>
          </fieldset>
          <div class="ix-row ix-split" style="margin:16px 0 10px"><strong>红外测温</strong><button id="ix-enable" class="plain">开启测温</button></div>
          <fieldset id="ix-thermal">
            <div class="ix-form">
              <label>增益<select id="ix-gain"><option value="0">高增益</option><option value="1">低增益</option><option value="2" selected>自动</option></select></label>
              <button id="ix-setgain" class="plain" style="align-self:end">应用增益</button>
              ${field('x','中心 X',960,320,1599)}${field('y','中心 Y',540,28,1051)}
              ${field('width','测区宽度',120,1,1280)}${field('height','测区高度',80,1,1024)}
            </div>
            <div class="ix-row"><button id="ix-point" class="plain">设为测温点</button><button id="ix-area" class="plain">测量矩形区域</button></div>
            <p>按 1080p 坐标输入。红外单画面可点击取点，再按按钮提交。</p>
          </fieldset>
          <p id="ix-ack" role="status"></p>
        </div>
        <p class="ix-split" id="ix-note"></p>
      </aside>
    </div>`;
  let device = 'acoustic', latest = {}, timer, generation = 0, busy = false, message = '';
  const val = (n, suffix='') => Number.isFinite(n) ? n + suffix : '—';
  const text = (id, value) => {el(id).textContent = value};
  const ackMode = {visible:'可见光',thermal:'红外',split:'分屏'};
  const asPoint = p => p ? p.join(', ') : '—';
  function chart(d) {
    const ctx = el('chart').getContext('2d'), pts = d.prpd || [];
    ctx.clearRect(0,0,950,220);
    ctx.fillStyle='#756f85';ctx.font='17px sans-serif';ctx.strokeStyle='#e3e2ed';
    const max = Math.max(.00000001,...pts.map(p=>Math.abs(p[1])));
    const scale = Math.max(1,...pts.map(p=>p[0])) <= 1 ? 360 : 1;
    for(let i=0;i<=4;i++){
      const x=95+204*i,y=18+42*i;
      ctx.beginPath();ctx.moveTo(x,18);ctx.lineTo(x,186);ctx.moveTo(95,y);ctx.lineTo(911,y);ctx.stroke();
      ctx.fillText(90*i+'°',x-12,211);
    }
    if (!pts.length) {
      ctx.fillText('等待有效的 PRPD 数据',399,96);
      return;
    }
    ctx.fillText(max.toPrecision(2),4,25);ctx.fillText('0 Pa',12,107);ctx.fillText('-'+max.toPrecision(2),4,186);
    ctx.fillStyle='#7050aeac';
    for(const [x,y] of pts) ctx.fillRect(95+816*(x*scale%360)/360,102-84*y/max,4,4);
  }
  function render(d) {
    latest=d;
    const sound = device==='acoustic';
    const ready=sound ? d.live : d.ready;
    const usbSound=sound && (d.hubs || []).some(h=>h.ports.some(p=>
      p.vid==='0483' && p.pid==='5740' && p.product==='Acoustic imager'));
    // During standby /devices and errors are from the last SDK scan. Hub data is live.
    const standby=usbSound && d.running===false;
    const replug=standby && /未检测到声纹模块|-105/.test(d.error || '');
    const warn=message || (!replug && d.error) || (!sound && d.infrared_ok===false ? '红外机芯自检异常，已暂停测温' : '');
    text('state',ready?(sound?'采集中':'控制在线'):d.live?'仅视频在线':warn?'连接异常':d.running?'连接中':standby?'USB 已接入':'未连接');
    el('state').className='ix-badge '+(ready?'live':warn?'warn':'');
    text('connect',d.running?(sound?'停止采集':'断开云台'):(sound?'开始采集':'连接云台'));
    el('connect').className=d.running?'plain':'primary';
    el('connect').disabled=busy || d.running==null;
    el('error').hidden=!warn;
    text('error',warn||'');
    el('empty').hidden=!!d.jpeg;
    el('image').hidden=!d.jpeg;
    if(d.jpeg) el('image').src='data:image/jpeg;base64,'+d.jpeg;
    else el('image').removeAttribute('src');
    text('placeholder',d.running?'等待视频帧':sound?(standby?'已识别声纹设备':'等待声纹采集'):'云台未连接');
    text('help',sound?(standby?'点击开始采集，重新检测模块并查看声场与局放图谱':'连接 DES-F140 后显示声场分布与局放图谱'):'检查云台供电与网口，连接后显示实时视频');
    el('save').disabled=!(d.live||d.temperature);
    const facts=sound?[
      ['峰值声压级',Number.isFinite(d.peak)?d.peak.toFixed(1)+' dB':'—'],
      ['峰值坐标',asPoint(d.source)],['采集帧号',val(d.frame)],
      ['局放分类',(d.discharges||[]).map(a=>['未检出','电晕','沿面','悬浮'][a.type]||'未知').join('、')||'—']
    ]:[['偏航',val(d.yaw,'°')],['俯仰',val(d.pitch,'°')],['图像模式',ackMode[d.mode]||'—'],
       [d.kind==='area'?'区域最高温':'点温',val(d.kind==='area'?d.temperature?.maximum:d.temperature?.point,' ℃')]];
    facts.forEach(([k,v],i)=>{text('key'+i,k);text('val'+i,v)});
    const info=sound?[
      ['SDK',d.sdk || (d.installed==null?'正在检测':d.installed?'已部署，待检测':'未部署')],['SDK 模块',standby && !warn?'待采集确认':val(d.devices,' 台')],
      ['麦克风',val(d.channels,' 通道')],['采样率',val(d.rate/1000,' kHz')],['固件',d.firmware||'—']
    ]:[['设备地址',d.host||'—'],['控制端口','UDP 1030'],['视频端口','RTSP 558'],['版本',d.version||'—'],
       ['测温机芯',d.radiometric==null?'待检测':d.radiometric?'测温版':'观瞄版'],['红外自检',d.infrared_ok==null?'待检测':d.infrared_ok?'正常':'异常'],['自检位',Number.isInteger(d.self_test)?'0x'+d.self_test.toString(16).toUpperCase():'—']];
    el('info').replaceChildren(...info.map(([k,v])=>{
      const div=document.createElement('div'),dt=document.createElement('dt'),dd=document.createElement('dd');
      dt.textContent=k;dd.textContent=v;div.append(dt,dd);return div;
    }));
    if(sound){
      el('band').disabled=!!d.running;
      if(d.running && d.settings) for(const k of Object.keys(d.settings)) el(k).value=d.settings[k];
      text('samples',d.samples?d.samples+' 个采样点 · 声压 / Pa':'等待采集');
      chart(d);
      const results=(d.discharges||[]).filter(v=>v.type>0).map(v=>
        (['轻微','警告','严重'][v.severity]||'等级未知')+' · 置信度 '+val(v.confidence));
      text('detail',results.join(' / ') || (d.live ? (d.camera?'可见光与声场叠加':'仅声场')+' · 峰值按声图网格定位':'尚无有效采集帧'));
    } else {
      const locked=busy || !d.ready || d.pending;
      el('motion').disabled=locked;
      el('enable').disabled=locked || !d.radiometric || (!d.enabled && !d.infrared_ok);
      el('thermal').disabled=locked || !d.radiometric || !d.enabled || !d.infrared_ok;
      text('enable',d.enabled?'关闭测温':'开启测温');
      text('ack',d.ack||'');
      const position = d.aim;
      const progress = {sent:'已发送，等待应答',accepted:'已应答，等待到位',reached:'已到位',
        rejected:'设备拒绝了角度指令',timeout:'未确认到位，请检查云台状态'};
      const actual = Number.isFinite(d.pitch) && Number.isFinite(d.yaw)
        ? '当前俯仰 ' + d.pitch + '°，偏航 ' + d.yaw + '°' : '等待角度回传';
      text('position',position && d.ready
        ? (progress[position.status]||'') + ' · 目标 ' + position.pitch + '° / ' + position.yaw + '° · ' + actual
        : actual);
      el('position').classList.toggle('ix-warning', !!position && ['timeout','rejected'].includes(position.status));
      const t=d.temperature;
      text('detail',!t?'暂无有效温度回传':d.kind==='area'?
        `最低 ${t.minimum} ℃ · 平均 ${t.mean} ℃ · 中心 ${t.center} ℃ · 热点 ${asPoint(t.hotspot)}`:
        '测温点 '+asPoint(t.xy));
    }
  }
  async function request(payload) {
    const id=++generation;
    clearTimeout(timer);
    if(payload){busy=true;message='';render(latest)}
    try {
      const r=await fetch('/api/inspection/'+device,{cache:'no-store',signal:AbortSignal.timeout(6000),
        ...(payload?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}:{})});
      const data=await r.json();
      if(id!==generation) return;
      busy=false;
      if(!r.ok){message=data.error||'提交失败';render(latest)}
      else render(data);
    } catch {
      if(id!==generation)return;
      busy=false;render({error:'控制台连接中断，正在重试'});
    } finally {
      if(id===generation && root.classList.contains('active') && !document.hidden)
        timer=setTimeout(()=>request(),latest.running?230:2000);
    }
  }
  function open(key){
    clearTimeout(timer);generation++;busy=false;device=key;message='';
    const sound=key==='acoustic';
    for(const tab of ['acoustic','gimbal'])el(tab).setAttribute('aria-pressed',String(key===tab));
    el('band').hidden=el('prpd').hidden=!sound;
    el('options').hidden=sound;
    text('name',sound?'其高 DES-F140 · 声成像':'瞻云 K8T-V3 · 双光预览');
    text('heading',sound?'采集参数':'云台控制');
    text('source',sound?'USB Type-C':'HEQ / V1.4.56');
    text('note',sound?'仅显示 SDK 实际返回的结果。没有分类结果或未检出时，不能排除局放。':'收到正常的 V3 状态帧后才开放控制。测温需要测温版机芯。');
    el('symbol').setAttribute('d',sound?'M17 34v4m6-9v14m6-20v26m7-32v38m7-30v22m6-16v10m6-7v4':'M23 24h26v24H23z M36 18v9m0 18v9M18 36h9m18 0h9M42 36a6 6 0 1 1-12 0a6 6 0 1 1 12 0');
    render({});request();
  }
  function send(action,fields=[],extra={}) {
    if(busy)return;
    const args={action,...extra};
    for(const name of fields){
      if(!el(name).reportValidity())return;
      args[name]=Number(el(name).value);
    }
    request(args);
  }
  for(const key of ['acoustic','gimbal'])el(key).onclick=()=>open(key);
  el('connect').onclick=()=>latest.running?send('stop'):send('start',device==='acoustic'?['low','high','range','mains']:[]);
  el('aim').onclick=()=>{if(confirm('请确认云台活动范围内无遮挡，执行指定角度？'))send('aim',['pitch','yaw'])};
  el('switch').onclick=()=>send('mode',[],{mode:el('mode').value});
  el('enable').onclick=()=>send('measure',[],{enable:!latest.enabled});
  el('point').onclick=()=>send('point',['x','y']);
  el('area').onclick=()=>send('area',['x','y','width','height']);
  el('setgain').onclick=()=>send('gain',['gain']);
  el('image').onclick=event=>{
    if(device!=='gimbal'||latest.mode!=='thermal'||el('thermal').disabled)return;
    const img=el('image'),r=img.getBoundingClientRect(),s=Math.min(r.width/img.naturalWidth,r.height/img.naturalHeight);
    const x=Math.round(960+1920*(event.clientX-r.left-r.width/2)/(s*img.naturalWidth));
    const y=Math.round(540+1080*(event.clientY-r.top-r.height/2)/(s*img.naturalHeight));
    if(x<320||x>1599||y<28||y>1051){message='选点超出红外成像范围';render(latest);return}
    message='';el('x').value=x;el('y').value=y;
  };
  el('save').onclick=()=>{
    const a=document.createElement('a');
    const blob=new Blob([JSON.stringify({device,saved:new Date().toISOString(),...latest},null,2)],{type:'application/json'});
    a.href=URL.createObjectURL(blob);a.download=device+'-'+Date.now()+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),3000);
  };
  function sync(){
    clearTimeout(timer);generation++;busy=false;
    if(root.classList.contains('active')&&!document.hidden) open(device);
  }
  document.addEventListener('teleop:view',sync);
  document.addEventListener('visibilitychange',sync);
  sync();
})();
