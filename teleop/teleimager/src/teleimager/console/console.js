"use strict";
const $ = id => document.getElementById(id);
const positions = { head: "头部", left_wrist: "左腕", right_wrist: "右腕", torso: "躯干" };
const types = { monocular: "单目", binocular: "双目", depth: "深度" };
const drivers = { opencv: "OpenCV", realsense: "RealSense", uvc: "UVC" };
const label = cam => positions[cam.position || cam.name.replace(/_camera$/, "")] || cam.name;
function optionText(cam) {
  const device = cam.model || cam.manufacturer;
  const status = cam.pending ? "切换中" : cam.online ? "" : "离线";
  return [label(cam), device, cam.model ? "" : cam.serial_number, status].filter(Boolean).join(" · ");
}
const size = mode => mode[0] + " × " + mode[1];
const describe = mode => size(mode) + " · " + mode[2] + " FPS";
const same = (a, b) => String(a) === String(b);
let cameras = [];
let active, draft, formKey, instance, expected, intent, token = "";
let connected = false, restarting = false, polling = false;
let frameURL, previewID = 0, request;
$("address").textContent = location.hostname;

function message(text, kind = "") {
  $("message").className = kind;
  $("message").textContent = text;
}

function clearPreview(text) {
  previewID++;
  request?.abort();
  $("photo").hidden = $("live").hidden = true;
  $("photo").removeAttribute("src");
  if (frameURL) URL.revokeObjectURL(frameURL);
  frameURL = null;
  $("empty").hidden = false;
  $("waiting").textContent = text;
}

async function fetchTimed(url, options, ms = 3500, controller = new AbortController()) {
  const timer = setTimeout(() => controller.abort(), ms);
  try {
    const res = await fetch(url, { ...options, cache: "no-store", signal: controller.signal });
    if (!res.ok) throw new Error(String(res.status));
    if (res.status === 202) return;
    return await (url.endsWith("/frame") ? res.blob() : res.json());
  } finally {
    clearTimeout(timer);
  }
}

// Only one outstanding frame request. Late responses cannot replace a different camera.
async function preview() {
  const id = previewID;
  const start = performance.now();
  if (!document.hidden && connected && !restarting && active?.online && !active.pending) {
    request = new AbortController();
    try {
      const image = await fetchTimed("/api/" + encodeURIComponent(active.name) + "/frame", {}, 2500, request);
      if (id !== previewID) return setTimeout(preview, 0);
      const previous = frameURL;
      frameURL = URL.createObjectURL(image);
      $("photo").src = frameURL;
      if (previous) URL.revokeObjectURL(previous);
      $("photo").hidden = $("live").hidden = false;
      $("empty").hidden = true;
    } catch {
      if (id === previewID) clearPreview("预览连接中断，正在重连…");
    }
  }
  setTimeout(preview, Math.max(10, 85 - (performance.now() - start)));
}

function controls() {
  const busy = !connected || restarting || !!active.pending;
  const modes = active.modes;
  const available = [...new Set(modes.map(size))];
  if (!available.includes(size(draft))) available.push(size(draft));
  const key = JSON.stringify([active.name, modes, size(draft), draft[2]]);
  if (formKey !== key) {
    formKey = key;
    $("resolution").replaceChildren(...available.map(value => new Option(value, value)));
    $("resolution").value = size(draft);
    const rates = modes.filter(m => size(m) === size(draft)).map(m => m[2]);
    if (!rates.includes(draft[2])) rates.push(draft[2]);
    $("rates").replaceChildren(...rates.map(fps => {
      const button = document.createElement("button");
      button.textContent = fps;
      button.setAttribute("aria-pressed", fps === draft[2]);
      button.onclick = () => {
        draft = [draft[0], draft[1], fps];
        controls();
        $("rates").querySelector('[aria-pressed="true"]').focus();
      };
      return button;
    }));
  }
  const dirty = !same(draft, active.mode);
  const defaults = same(draft, active.default);
  $("resolution").disabled = busy || !active.online || available.length < 2;
  for (const btn of $("rates").children) btn.disabled = busy || !active.online;
  $("reset").disabled = busy || defaults;
  $("apply").disabled = busy || !dirty || (!defaults && !active.online);
  if (active.pending) message("正在重开相机并校验画面…");
  else if (!connected || restarting) message("等待相机服务恢复…");
  else if (dirty) message("当前设置为 " + describe(active.mode));
  else if (active.failed) message("切换失败，已保留原参数。", "bad");
  else if (!active.online) message("相机离线，正在重试连接。");
  else if (!modes.length) message("未读取到其他可用模式。");
  else if (expected && same(active.mode, expected)) message("新参数已生效并保存", "good");
  else message("当前参数已生效");
}

$("resolution").onchange = event => {
  const choices = active.modes.filter(mode => size(mode) === event.target.value);
  const selected = choices.find(m => m[2] === draft[2]) || choices.find(m => m[2] === 30) || choices[0];
  draft = selected || (size(active.mode) === event.target.value ? active.mode : active.default);
  controls();
};
$("reset").onclick = () => { draft = active.default; controls(); };

function select(cam) {
  const changed = active?.name !== cam.name;
  if (changed || !same(cam.mode, active.mode) || cam.pending || (active.pending && !cam.pending) ||
      (expected && cam.failed)) {
    draft = cam.pending || cam.mode;
    if (changed || cam.failed) expected = null;
    if (changed || !same(cam.mode, active.mode)) clearPreview("正在加载画面…");
  }
  active = cam;
  $("cameras").value = cam.name;
  if (cam.pending || !cam.online) clearPreview(cam.pending ? "正在切换采集模式…" : "暂无画面，正在重连…");
  $("actualSize").textContent = cam.online ? size(cam.mode) : "—";
  $("actualFps").textContent = cam.online && cam.measured ? cam.measured.toFixed(1) + " FPS" : "—";
  $("driver").textContent = drivers[cam.driver] || cam.driver;
  $("position").textContent = label(cam);
  $("serial").textContent = cam.serial_number || "未上报";
  $("model").textContent = cam.model || (cam.manufacturer ? "未上报（厂商 " + cam.manufacturer + "）" : "未上报");
  const output = cam.imaging_type === "depth" ? (cam.depth_enabled ? " · 彩色与深度" : " · 仅彩色") : "";
  $("imaging").textContent = (types[cam.imaging_type] || (cam.binocular ? "双目" : "单目")) + output;
  $("format").textContent = cam.format;
  $("zmq").textContent = cam.zmq || "未启用";
  $("webrtc").textContent = cam.webrtc ? cam.codec.toUpperCase() + " · " + cam.webrtc : "未启用";
  $("stream").hidden = !cam.webrtc;
  if (cam.webrtc) {
    const target = new URL("/", location.origin);
    target.port = cam.webrtc;
    $("stream").href = target;
  }
  controls();
}

$("cameras").onchange = event => {
  const cam = cameras.find(c => c.name === event.target.value);
  if (!cam) return;
  select(cam);
};

function renderCameras(list) {
  cameras = list;
  const picker = $("cameras");
  picker.disabled = restarting || !list.length;
  const count = list.filter(c => c.online && !c.pending).length;
  $("count").textContent = count + " / " + list.length + " 在线";
  $("count").className = !count ? "" : count === list.length ? "on" : "partial";
  if (!list.length) {
    if (active) $("dialog").close();
    active = expected = formKey = null;
    picker.replaceChildren(new Option("暂无相机", ""));
    $("resolution").replaceChildren();
    $("rates").replaceChildren();
    $("reset").disabled = $("apply").disabled = $("resolution").disabled = true;
    for (const field of document.querySelectorAll("dd, .metrics b")) field.textContent = "—";
    $("stream").hidden = true;
    message("");
    clearPreview("未启用彩色相机");
    return;
  }
  // Never replace the native select during ordinary FPS updates.
  if (list.length !== picker.options.length ||
      list.some((c, i) => picker.options[i].value !== c.name)) {
    picker.replaceChildren(...list.map(c => new Option(optionText(c), c.name)));
  }
  list.forEach((cam, i) => {
    const text = optionText(cam);
    if (picker.options[i].text !== text) picker.options[i].text = text;
  });
  // Keep the selected camera even while offline, so an edit cannot target another device.
  const choice = list.find(c => c.name === active?.name) || list.find(c => c.online) || list[0];
  if (active && active.name !== choice.name) $("dialog").close();
  select(choice);
}

function render(state) {
  if (instance !== state.instance) {
    if (instance) {
      $("dialog").close();
      active = active && {name: active.name};
      expected = null;
      clearPreview("服务已重启，正在获取画面…");
    }
    instance = state.instance;
    restarting = false;
  }
  connected = true;
  if (state.restarting) restarting = true;
  $("profile").textContent = state.profile;
  $("connection").textContent = restarting ? "重启中" : "已连接";
  $("connection").classList.toggle("on", !restarting);
  $("restart").disabled = restarting;
  renderCameras(state.cameras);
}

async function poll() {
  if (polling) return;
  polling = true;
  try {
    render(await fetchTimed("/api/status"));
  } catch {
    connected = false;
    $("connection").textContent = restarting ? "重启中" : "连接中断";
    $("connection").classList.remove("on");
    $("restart").disabled = true;
    $("cameras").disabled = true;
    $("count").className = "";
    $("count").textContent = "等待连接";
    clearPreview(restarting ? "相机服务重启中，正在等待恢复…" : "服务连接中断，正在重连…");
    $("actualFps").textContent = $("actualSize").textContent = "—";
    if (active) controls();
  } finally {
    polling = false;
  }
}

function confirmAction(restart) {
  intent = restart ? {url: "/api/restart"} :
    {url: "/api/" + encodeURIComponent(active.name) + "/mode", mode: draft};
  $("title").textContent = restart ? "重启相机服务？" : "应用" + label(active) + "相机参数？";
  $("description").textContent = restart ?
    "所有相机会暂时断流，未保存的调整将丢失。请先停止录制，页面会自动重连。" :
    describe(draft) + "。仅重开此相机，验证失败会自动恢复原参数。";
  $("credentials").hidden = !!token;
  $("key").required = !token;
  $("error").textContent = "";
  $("submit").textContent = restart ? "确认重启" : "确认应用";
  $("dialog").showModal();
}
$("apply").onclick = () => confirmAction(false);
$("restart").onclick = () => confirmAction(true);
$("cancel").onclick = () => $("dialog").close();
$("dialog").onclose = () => { $("key").value = ""; };
$("confirm").onsubmit = async event => {
  event.preventDefault();
  const key = token || $("key").value.trim();
  $("submit").disabled = true;
  try {
    await fetchTimed(intent.url, {
      method: "POST", headers: {Authorization: "Bearer " + key, "Content-Type": "application/json"},
      body: JSON.stringify(intent.mode || {})
    });
    token = key;
    $("dialog").close();
    if (intent.mode) {
      expected = intent.mode;
      $("apply").disabled = true;
      message("正在应用参数…");
    } else {
      restarting = true;
      clearPreview("相机服务重启中…");
    }
    poll();
  } catch (error) {
    if (error.message === "401") {
      token = "";
      $("credentials").hidden = false;
      $("key").required = true;
      $("key").select();
    }
    $("error").textContent = ({
      400: "相机不支持此组合，请重新选择。", 401: "管理令牌有误，请重新输入。",
      403: "请通过本机 HTTPS 页面操作。", 409: "参数已生效或服务忙，请稍后检查。"
    })[error.message] || "请求未得到确认，请检查连接和当前参数。";
  } finally {
    $("submit").disabled = false;
  }
};
$("fullscreen").onclick = () => document.fullscreenElement ?
  document.exitFullscreen() : $("screen").requestFullscreen();
if (!document.fullscreenEnabled) $("fullscreen").hidden = true;
document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearPreview("正在加载画面…");
  else poll();
});
poll();
setInterval(poll, 900);
preview();
