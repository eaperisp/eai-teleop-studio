(() => {
  'use strict';
  const root=document.getElementById('lidarView');
  const el=id=>root.querySelector('#lc-'+id);
  root.innerHTML=`
    <header class="page-title"><div><h1>激光雷达</h1><p>Livox · 点云与惯性数据 · 只读订阅</p></div>
      <div class="ix-tabs"><button id="lc-top" aria-pressed="true">俯视 XY</button><button id="lc-side" aria-pressed="false">侧视 XZ</button></div>
    </header>
    <div class="ix-layout"><section class="ix-block">
      <div class="ix-row ix-top"><strong>实时点云</strong><span id="lc-state" class="ix-badge">等待数据</span></div>
      <canvas id="lc-map" aria-label="雷达坐标系内的采样点"></canvas>
      <dl class="ix-facts"><div><dt>原始点数</dt><dd id="lc-count">—</dd></div><div><dt>有效回波</dt><dd id="lc-valid">—</dd></div><div><dt>源帧率</dt><dd id="lc-hz">—</dd></div><div><dt>最远回波</dt><dd id="lc-max">—</dd></div></dl>
      <div class="ix-output"><p id="lc-pointer">移动指针查看坐标</p><button class="plain" id="lc-save" disabled>导出采样点 CSV</button></div>
    </section>
    <aside class="ix-block ix-aside">
      <div class="ix-row"><h2>显示设置</h2><small>仅影响本页</small></div>
      <div class="ix-form"><label>显示半径<select id="lc-range"><option>3</option><option selected>6</option><option>12</option><option>25</option><option>50</option></select></label>
      <label>着色方式<select id="lc-color"><option value="height">高度 Z</option><option value="intensity">反射强度</option></select></label></div>
      <div><div id="lc-legend"></div><div class="ix-row"><small id="lc-low"></small><small id="lc-high"></small></div></div>
      <button class="primary" id="lc-pause" disabled>暂停画面</button>
      <p id="lc-error" class="ix-warning" role="alert" hidden></p>
      <dl class="ix-desc ix-split"><div><dt>点云话题</dt><dd>/livox/lidar</dd></div>
        <div><dt>坐标系</dt><dd id="lc-frame">—</dd></div><div><dt>帧序号</dt><dd id="lc-seq">—</dd></div><div><dt>采样点数</dt><dd id="lc-size">—</dd></div>
        <div><dt>服务器帧龄</dt><dd id="lc-age">—</dd></div></dl>
      <div class="ix-row ix-split"><strong>惯性测量</strong><small>/livox/imu</small></div>
      <dl class="ix-desc" id="lc-axes"><div><dt>加速度</dt><dd id="lc-acc">—</dd></div><div><dt>角速度</dt><dd id="lc-vel">—</dd></div></dl>
      <p>三轴按 X、Y、Z 顺序显示驱动原始值。点云按帧抽样，中心为雷达原点，每圈为显示半径的四分之一。暂停本页不影响导航。</p>
    </aside></div>`;
  const canvas=el('map'), ctx=canvas.getContext('2d');
  let top=true, paused=false, frame={}, timer, generation=0, geometry=null;
  const label=(key,v)=>{el(key).textContent=v??'—'};
  const colors=['#6489ff','#669efb','#4ac5ff','#4ce1ed','#4ddfc7','#76ebac','#bce788','#f9df71','#ffa475','#fb8871'];
  const visible=()=>root.classList.contains('active')&&!document.hidden;
  function draw(){
    if(!visible())return;
    const w=canvas.clientWidth,h=canvas.clientHeight,scale=Math.min(2,devicePixelRatio||1);
    if(!w||!h)return;
    if(canvas.width!==Math.round(w*scale)||canvas.height!==Math.round(h*scale)){
      canvas.width=Math.round(w*scale);canvas.height=Math.round(h*scale);
    }
    ctx.setTransform(scale,0,0,scale,0,0);
    ctx.clearRect(0,0,w,h);
    const r=Math.min(w,h)/2-28, range=+el('range').value, unit=r/range;
    geometry={w,h,unit};
    ctx.translate(w/2,h/2);
    ctx.strokeStyle='#314660';ctx.fillStyle='#9eb6d6';ctx.font='12px system-ui';ctx.lineWidth=1;
    for(let i=1;i<=4;i++){
      ctx.beginPath();ctx.arc(0,0,r*i/4,0,Math.PI*2);ctx.stroke();
      ctx.fillText(range*i/4+' m',5,-r*i/4+14);
    }
    ctx.beginPath();ctx.moveTo(-r,0);ctx.lineTo(r,0);ctx.moveTo(0,-r);ctx.lineTo(0,r);ctx.stroke();
    ctx.fillText(top?'+X':'+Z',-8,-r-8);ctx.fillText(top?'+Y':'−X',-r-22,4);ctx.fillText(top?'−Y':'+X',r+6,4);
    const height=el('color').value==='height';
    label('low',height?'−2 m':'0');label('high',height?'+2 m':'255');
    for(const [x,y,z,a] of frame.points_cm||[]){
      const u=(top?-y:x)*unit/100,v=(top?-x:-z)*unit/100;
      if(u*u+v*v>r*r)continue;
      const p=height?(z+200)/400:a/255;
      ctx.fillStyle=colors[Math.max(0,Math.min(colors.length-1,Math.floor(p*colors.length)))];
      ctx.fillRect(u-1,v-1,2,2);
    }
    ctx.fillStyle='#fafaff';ctx.beginPath();ctx.arc(0,0,4,0,Math.PI*2);ctx.fill();
    if(!frame.live){ctx.textAlign='center';ctx.fillText(frame.error?'点云不可用':'等待雷达数据',0,28);ctx.textAlign='start'}
  }
  function show(d) {
    frame=d;
    label('state',paused?'已暂停':d.live?'点云在线':d.error?'连接异常':'等待数据');
    el('state').className='ix-badge '+(paused?'':d.live?'live':d.error?'warn':'');
    el('error').hidden=!d.error;label('error',d.error||'');
    el('pause').disabled=el('save').disabled=!d.live;
    label('pause',paused?'恢复实时画面':'暂停画面');
    for(const k of ['count','valid','seq','frame'])label(k,d[k]);
    label('hz',d.hz?d.hz+' Hz':null);label('max',d.live?d.farthest+' m':null);
    label('size',d.points_cm?.length);label('age',paused?'已冻结':d.live?d.age_ms+' ms':null);
    label('acc',d.imu?.linear_acceleration?.join(' / '));label('vel',d.imu?.angular_velocity?.join(' / '));
    draw();
  }
  function sync(){
    clearTimeout(timer);
    const id=++generation;
    if(!visible()||paused)return;
    async function poll(){
      try{
        const res=await fetch('/api/inspection/lidar',{cache:'no-store',signal:AbortSignal.timeout(3500)});
        if(!res.ok)throw new Error();
        const d=await res.json();
        if(id===generation)show(d);
      }catch{if(id===generation)show({error:'控制台连接中断，正在重试'})}
      if(id===generation&&visible()&&!paused)timer=setTimeout(poll,frame.error?1500:245);
    }
    show({});poll();
  }
  for(const id of ['top','side'])el(id).onclick=()=>{
    top=id==='top';el('top').setAttribute('aria-pressed',String(top));el('side').setAttribute('aria-pressed',String(!top));draw();
  };
  canvas.onpointermove=e=>{
    if(!geometry)return;
    const {w,h,unit}=geometry,a=(e.offsetX-w/2)/unit,b=(h/2-e.offsetY)/unit;
    label('pointer',top?'X '+b.toFixed(2)+' m   ·   Y '+(-a).toFixed(2)+' m':'X '+a.toFixed(2)+' m   ·   Z '+b.toFixed(2)+' m');
  };
  el('pause').onclick=()=>{paused=!paused;show(frame);sync()};
  el('range').onchange=el('color').onchange=draw;
  el('save').onclick=()=>{
    if(!frame.live)return;
    const rows=['x_m,y_m,z_m,intensity',...frame.points_cm.map(([x,y,z,i])=>[x/100,y/100,z/100,i].join(','))];
    const link=document.createElement('a');
    link.download='livox-'+frame.seq+'.csv';link.href=URL.createObjectURL(new Blob([rows.join('\n')],{type:'text/csv'}));
    link.click();setTimeout(()=>URL.revokeObjectURL(link.href),3000);
  };
  new ResizeObserver(draw).observe(canvas);
  document.addEventListener('teleop:view',sync);document.addEventListener('visibilitychange',sync);sync();
})();
