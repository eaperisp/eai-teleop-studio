'use strict';
const $ = sel => document.querySelector(sel);
const sides = ['left','right'];
const cards = {};
let socket, packet, xr, gl, reference, error = '', lastPacket = 0;
let held = {}, xrTargets = {}, xrTime = 0, driving = false;
let serialPresent;
async function checkSerial() {
  try {
    serialPresent = (await (await fetch('/api/diagnostic')).json()).serial_present;
  } catch { serialPresent = undefined; }
}
checkSerial();
setInterval(checkSerial, 5000);
const mode = () => $('#mode').value;
const selected = side => $('#side').value === 'both' || $('#side').value === side;
const mine = () => packet?.mine && performance.now() - lastPacket < 350;
function send(msg) {
  if (socket?.readyState === 1 && socket.bufferedAmount < 1024) {
    socket.send(JSON.stringify(msg));
  } else socket?.close();
}
function reset() {
  held = {}; xrTargets = {}; driving = false;
  document.querySelectorAll('.pressed').forEach(b => b.classList.remove('pressed'));
}
function release() {
  reset();
  if (packet?.mine) send({op:'release'});
  if (xr) xr.end().catch(() => {});
}
function refresh() {
  const connected = !!packet, own = mine(), manual = mode() === 'manual';
  const onboard = packet?.transport === 'g1d-internal';
  $('#confirm').hidden = !onboard || !!own;
  $('.eyebrow').textContent = onboard ? 'G1-D  /  DEX1-1  ·  本体内接' : 'UNITREE  /  DEX1-1';
  const ready = connected && !packet.blocked && sides.every(s => !selected(s) || packet.feedback[s].online);
  $('#network').textContent = connected ? '本体已连接' : '正在重连';
  $('#network').classList.toggle('good', connected);
  $('#mode').disabled = $('#side').disabled = $('#code').disabled = !!own;
  $('#release').disabled = !own;
  $('#claim').disabled = !ready || packet.occupied || !$('#code').value || (onboard && !$('#idle').checked);
  $('#claim').hidden = !!own && !manual;
  $('#claim').textContent = own ? '已接管' : '接管控制';
  $('#enterXR').hidden = !own || manual;
  $('#guide').textContent = manual
    ? '滑块只设置目标。按住按钮才会发送指令，松开即停止发送。0% 为闭合，100% 为张开。'
    : '在支持 WebXR 透视模式的头显中打开本页，接管后进入 XR。松开侧握键停止发送该侧指令，退出 XR 释放控制。';
  const notice = $('#message');
  notice.className = error || !ready ? 'warn' : own ? 'ok' : '';
  notice.textContent = error || (!connected ? '连接中断，已停发指令。' :
    packet.occupied && !packet.mine ? '其他终端正在控制夹爪，当前仅可查看。' :
    packet.blocked ? packet.blocked :
    !ready && onboard ? '所选夹爪没有有效电机反馈，请检查本体状态。' :
    !ready ? (serialPresent === false ? '所选夹爪无反馈，本体未识别到串口。请检查供电、转接板和 Dex1 桥接服务。'
      : '所选夹爪暂无有效反馈。请检查供电、串口和 Dex1 桥接服务。') :
    own ? (packet.active ? '正在发送控制指令' : manual ? '已接管，按住下方按钮控制夹爪。' : '已接管，请在头显中进入 XR。') :
    packet.reason || '已收到夹爪反馈，输入本体控制码后可以接管。');
  for (const side of sides) {
    const c = cards[side], s = packet?.feedback[side], online = !!s?.online;
    const fraction = online ? Math.min(1,Math.max(0,s.q / packet.travel)) : .5;
    c.classList.toggle('online',online);
    const info = c.querySelector('.motor');
    info.hidden = !onboard;
    if (onboard) info.textContent = 'rt/lowstate  ·  电机 '+(side==='left'?'31':'33')+
      (online ? '  ·  '+packet.voltage[side].toFixed(1)+' V' : '');
    c.querySelector('.manual').hidden = !manual;
    c.querySelector('.xr').hidden = manual;
    const badge = c.querySelector('.badge');
    badge.textContent = !online ? '无反馈' : !selected(side) ? '仅监测' : s.command != null ? '控制中' : '在线';
    badge.classList.toggle('good',online);
    c.querySelector('.actual').textContent = online ? Math.round(fraction*100)+'%' : '—';
    c.querySelector('.position').textContent = online ? s.q.toFixed(2)+' rad' : '—';
    c.querySelector('.age').textContent = !online ? '—' : s.age_ms+' ms';
    c.querySelectorAll('.jaw').forEach((jaw,i)=>jaw.setAttribute('transform','translate('+(i?1:-1)*fraction*60+' 0)'));
    c.querySelectorAll('button').forEach(b => b.disabled = !(manual && own && selected(side) && online));
  }
}

function drive() {
  if (!mine()) return;
  const active = mode()==='manual' ? Object.fromEntries(Object.entries(held).map(([s,x])=>[s,x.value]))
    : xr && performance.now()-xrTime < 100 ? xrTargets : {};
  if (Object.keys(active).length) {
    send({op:mode(), targets:active, nonce:packet.nonce});
    driving = true;
  } else if (driving) {
    send({op:'stop'}); driving = false;
  }
}
for (const side of sides) {
  const c = $('#device').content.firstElementChild.cloneNode(true);
  cards[side] = c;
  c.id = side;
  c.querySelector('h2').textContent = side === 'left' ? '左夹爪' : '右夹爪';
  c.querySelector('.side').textContent = side === 'left' ? 'L' : 'R';
  const slider = c.querySelector('input');
  slider.oninput = () => c.querySelector('output').textContent = slider.value+'%';
  for (const b of c.querySelectorAll('button')) {
    b.disabled = true;
    b.oncontextmenu = e=>e.preventDefault();
    const start = id => {
      if (!mine() || b.disabled || held[side]) return;
      held[side] = {id,value:b.dataset.target==='custom' ? slider.valueAsNumber/100 : Number(b.dataset.target)};
      b.classList.add('pressed');
    };
    const end = id => {
      if (held[side]?.id !== id) return;
      delete held[side];
      b.classList.remove('pressed');
      if (!Object.keys(held).length && driving) {
        send({op:'stop'}); driving=false;
      }
    };
    b.onpointerdown = e=>{if(e.button===0){b.setPointerCapture(e.pointerId); start(e.pointerId);}};
    b.onlostpointercapture = b.onpointerup = b.onpointercancel = e=>end(e.pointerId);
    b.onkeydown = e=>{if([' ','Enter'].includes(e.key)){e.preventDefault();if(!e.repeat) start('key');}};
    b.onkeyup = e=>{if([' ','Enter'].includes(e.key)) end('key');};
    b.onblur = ()=>end('key');
  }
  $('#cards').append(c);
}
$('#idle').onchange = $('#side').onchange = $('#mode').onchange = $('#code').oninput = ()=>{error='';refresh();};
$('#claim').onclick = ()=>{
  error='';
  send({op:'claim', key:$('#code').value, side:$('#side').value, mode:mode(), confirm_internal:$('#idle').checked});
  $('#idle').checked=false;
  $('#code').value='';
  refresh();
};
$('#release').onclick = release;
window.addEventListener('blur',()=>{if(mode()==='manual') release();});
window.addEventListener('pagehide',release);
document.addEventListener('visibilitychange',()=>{if(document.hidden && !xr) release();});
window.addEventListener('keydown',e=>{if(e.key==='Escape') release();});

function xrFrame(t, frame) {
  if (frame.session !== xr || !mine()) return;
  gl.bindFramebuffer(gl.FRAMEBUFFER, xr.renderState.baseLayer.framebuffer);
  gl.clearColor(0,0,0,0);
  gl.clear(gl.COLOR_BUFFER_BIT);
  const next = {};
  if (xr.visibilityState === 'visible') {
    for (const src of xr.inputSources) {
      const side = src.handedness, buttons = src.gamepad?.buttons;
      if (!sides.includes(side) || !selected(side) || !src.gripSpace ||
          !frame.getPose(src.gripSpace,reference) || src.gamepad?.mapping !== 'xr-standard') continue;
      if (buttons[1]?.pressed && Number.isFinite(buttons[0]?.value)) next[side] = 1-buttons[0].value;
    }
  }
  xrTime = performance.now(); xrTargets = next;
  xr.requestAnimationFrame(xrFrame);
}
$('#enterXR').onclick = async ()=>{
  if (!mine() || xr || mode() !== 'xr') return;
  try {
    if (!navigator.xr) throw Error('当前设备不支持 WebXR，请从头显打开');
    xr = await navigator.xr.requestSession('immersive-ar', {requiredFeatures:['local']});
    xr.addEventListener('end',()=>{xr=null;release();});
    if (!mine()) return release();
    gl = document.createElement('canvas').getContext('webgl',{xrCompatible:true,alpha:true});
    xr.updateRenderState({baseLayer:new XRWebGLLayer(xr,gl)});
    reference = await xr.requestReferenceSpace('local');
    xr.requestAnimationFrame(xrFrame);
  } catch (e) {
    error='无法进入 XR。'+e.message;release();refresh();
  }
};
function connect() {
  socket = new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ws');
  socket.onmessage = event=>{
    const next = JSON.parse(event.data);
    if (next.error) error=next.error;
    if (packet?.mine && !next.mine) {reset(); if(xr) xr.end().catch(()=>{});}
    if (!packet && next.transport === 'g1d-internal') {
      $('#side').value = 'left';
      $('#idle').checked = false;
      for (const c of Object.values(cards)) {
        c.querySelector('input').value = '5';
        c.querySelector('output').textContent = '5%';
      }
    }
    packet=next;lastPacket=performance.now();
    refresh();drive();
  };
  socket.onclose = ()=>{
    packet=null;reset();if(xr) xr.end().catch(()=>{});
    refresh();setTimeout(connect,1800);
  };
}
setInterval(()=>{if(packet && performance.now()-lastPacket>(packet.mine?350:2000)){reset();socket.close();}},100);
refresh();
connect();
