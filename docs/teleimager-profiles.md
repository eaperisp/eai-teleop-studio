# Teleimager 多机型部署

本页覆盖相机采集、预览与订阅。机器人控制器、末端执行器、IK 和数据录制另行配置。每台物理相机只由一个采集进程打开。

## 选用机型

| 机型 | 配置文件 | 相机顺序 | WebRTC | ZMQ 图像 |
|---|---|---|---|---|
| G1 | [g1.yaml](../teleop/teleimager/src/teleimager/profiles/g1.yaml) | 双目头部，腕部默认关闭 | 60001 | 55555 |
| G1-D | [g1d.yaml](../teleop/teleimager/src/teleimager/profiles/g1d.yaml) | 头、左腕、右腕 | 60001–60003 | 55555–55557 |
| H2 | [cam_config_server.yaml](../teleop/teleimager/cam_config_server.yaml) | 头、躯干、左腕、右腕 | 60001–60004 | 55555–55558，另有头部 RGB-D 55560 |

从仓库根目录以可编辑方式安装。优先级为命令行选项、`TELEIMAGER_CONFIG`、`TELEIMAGER_PROFILE`，无参数默认沿用 H2 配置及 [H2 配置生成工具](../tools/generate_h2_camera_config.py)。自定义机型可复制一份 YAML 到项目外，使用 `--config /绝对路径/cameras.yaml`。图像尺寸顺序为高、宽。换设备后用实际硬件标识替换示例序列号。

- G1 使用 PyUVC 的 MJPG 模式。头部为 1280×480 横向双目。确保服务用户有对应 USB 权限。
- G1-D 头部使用 RealSense SDK 序列号，腕部使用设备序列号、USB 接口和视频索引定位。不要把 SDK 序列号替换为 USB 设备号。三路默认为 640×480、30 FPS。腕部 OpenCV 使用两个 V4L2 缓冲区，让驱动在解码上一帧时继续接收下一帧。
- H2 保留原有盒子部署方式。示例采用 YUYV 彩色图和 FFmpeg 读取的 Z16 深度图。生成其他组合后，以实际 YAML 为准。

## 机载环境

本体模板面向 `unitree` 用户、`/home/unitree/eai-teleop-studio` 和 Conda 环境 `teleimager`。使用 Python 3.10 和 NumPy 1.26。若新环境已从原厂 Jetson 环境克隆并保留了硬件依赖，执行以下命令重新绑定项目路径。原厂 `tv` 保持不变。

```bash
cd ~/eai-teleop-studio
source ~/miniconda3/etc/profile.d/conda.sh
conda activate teleimager
python -m pip install --no-index --no-build-isolation --no-deps -e teleop/teleimager
python -m pip check
python -c 'import teleimager, uvc, cv2, aiortc, av, zmq, pyrealsense2; print(teleimager.__file__)'
for profile in g1 g1d h2; do
    teleimager-server --profile "$profile" --check-config
done
python -m unittest discover -s teleop/teleimager/tests
python -m unittest tools.test_generate_h2_camera_config
```

同机遥操作客户端在独立的 `teleop` 环境执行同样的可编辑安装。全新环境请安装 `teleop/teleimager[server]`，并为 D435 单独准备与系统匹配的 `pyrealsense2` 和 `librealsense2`。H2 深度采集还需要 FFmpeg。配置校验和上述测试均不会开启物理相机。设备发现 `--cf` 会探测视频节点，只在相机空闲时运行，RealSense 发现时加 `--rs`。

## 系统服务与访问范围

[机载服务](../systemd/eai-teleimager.service) 默认读取 `~/.config/eai-teleimager/server.env`。先准备同目录下的 `cert.pem` 和 `key.pem`，证书 SAN 应包含浏览器访问的 IP 或域名。私钥仅限服务账户读取。更换证书后，浏览器或 VR 客户端需要重新核对信任。不要将私钥加入 Git。

服务模板默认只允许本机订阅图像。以下为允许工作站所在网段访问的配置示例，请按部署网络调整。ZMQ 图像为明文，过滤来源地址不能代替加密和身份验证。配置查询仅限本机。手动运行时应先设置同样的环境变量，旧盒子直接运行程序的默认监听地址为全部网卡。

```ini
TELEIMAGER_PROFILE=g1d
TELEIMAGER_CONFIG_HOST=127.0.0.1
TELEIMAGER_ZMQ_HOST=0.0.0.0
TELEIMAGER_ZMQ_ALLOW=127.0.0.1/32,192.168.40.0/22
TELEIMAGER_RELOAD_UVC=0
```

- 本机 Teleop 客户端使用 `ImageClient(host="127.0.0.1")`。远程 Unitask 按表中的 ZMQ 端口直接订阅单段 JPEG。配置缓存按服务地址和端口分开存放于 `~/.cache/teleimager/`，可通过 `XDG_CACHE_HOME` 调整。
- WebRTC 访问 `https://<本体地址>:60001/`，可使用 `?codec=vp8`、`?codec=h264` 和 `?autostart=1&embed=1`。每路 `/healthz` 根据是否在两秒内收到新帧返回 200 或 503。完整解码仍需建立 WebRTC 连接。
- `webrtc.bitrate` 单位为 bit/s，依次设定 min、default、max。H.264 的 `gop_length` 单位为帧。OpenCV 可配置 `buffer_size`。默认不重载 UVC 内核模块。
- 相机由独立线程打开、采集和释放，失败后单路重连。启动检查允许部分相机离线，部署验收应使用下方严格检查。采集故障不会用旧帧重复冒充新帧。

### 相机预览与设置

机载服务使用同一张 HTTPS 证书提供 `https://<本体地址>:60010/`。原来的单路 WebRTC 页面也有入口。手动启动时先设置 `TELEIMAGER_CONSOLE_PORT=60010`，设为 0 或不设置即不启动页面。只在可信网络启用，并核对证书。页面随 `TELEIMAGER_WEBRTC_HOST` 监听，访问者可只读预览已启用的彩色相机。深度和 RGB-D 仍由原通道传输。预览按需获取最新 JPEG，最高约 12 FPS。页面的采集帧率来自相机线程，实际值可能受 USB 带宽和编码负载限制。

从「选择相机」下拉框切换预览。列表按启用的物理彩色相机生成，只有一路时自动选中。H2 的头部、躯干、左腕和右腕各占一项，配套深度节点和 RGB-D 合成输出不会重复列出。离线设备保留原位置，恢复后自动刷新。

相机参数区显示安装位置、成像类型、型号、序列号、分辨率与帧率。位置由相机主题决定。RealSense 读取 SDK 序列号，USB 相机保留序列号前导零。设备型号缺失或与序列号重复时显示「未上报」及可用的厂商信息。深度相机单独标明是否仅采集彩色图。设备信息只读，局域网预览用户可见。若硬件没有上报准确型号或成像类型，可在对应相机的 YAML 中补充 `model` 和 `imaging_type`，后者支持 `monocular`、`binocular` 和 `depth`。

首次启用时，服务会在本机生成权限为 0600 的管理令牌。仅应用参数和重启时需要令牌。先在机器人上执行以下命令，再把输出粘贴到页面弹窗。

```bash
cat ~/.config/eai-teleimager/management.token
```

1. 选择相机、分辨率和帧率。可选组合取自 RealSense、PyUVC 或 Linux V4L2 驱动。启用 RealSense 深度时只列出彩色与深度共有的模式。未能枚举模式时保留预览和恢复默认功能。
2. 点击「应用并保存」。该路会短暂停流，试读三帧并校验分辨率，OpenCV 同时校验驱动帧率。校验和落盘成功后再发布新画面并更新本机配置查询。失败时使用原参数重连。请先结束采集，依赖固定尺寸、标定数据或缓存配置的客户端可能需要重新连接或调整。
3. 成功的修改保存在 `~/.config/eai-teleimager/modes-<配置摘要>.json`。切换机型、更换序列号或修改 YAML 内容会使用独立的覆盖配置。「恢复默认」后点击「应用并保存」可移除该路覆盖。原始 YAML 保持不变。停服后移走对应覆盖文件也可恢复。
4. 需要重启所有相机时，点击「重启相机服务」并确认。机载模板通过 `TELEIMAGER_SYSTEMD_RESTART=1` 和 `Restart=always` 让 systemd 在正常退出后重新启动，等待约 10 秒再初始化。独立运行时在同一进程重建服务。重启会中断全部视频流，控制台自动重连，原 WebRTC 会话需重新建立。页面没有 sudo 权限。

### 切换与回退

以下步骤适用于原机载服务名为 `teleimager.service` 的设备。切换会短暂停流。先验证服务文件，再设置临时回退定时器。保持同一个终端直到验收完成。

```bash
sudo install -m 0644 systemd/eai-teleimager.service /etc/systemd/system/eai-teleimager.service
sudo systemctl daemon-reload
sudo systemd-analyze verify /etc/systemd/system/eai-teleimager.service
rb=eai-camera-fallback-$(date +%s)
sudo systemd-run --unit="$rb" --on-active=240s --timer-property=AccuracySec=1s \
  /bin/sh -c 'systemctl disable --now eai-teleimager.service; systemctl enable --now teleimager.service'
systemctl is-active --quiet "$rb.timer" && sudo systemctl start eai-teleimager.service
~/miniconda3/envs/teleimager/bin/python -m teleimager.healthcheck --profile g1d
journalctl -u eai-teleimager.service -n 30 --no-pager
```

确认头部及两腕画面、左右映射、局域网订阅和帧率，全部通过后在定时器到期前完成切换。若使用自定义 YAML，验收时以同一个 `--config` 参数替代 `--profile g1d`。

```bash
systemctl is-active --quiet eai-teleimager.service &&
  systemctl is-active --quiet "$rb.timer" &&
  sudo systemctl enable eai-teleimager.service &&
  sudo systemctl disable teleimager.service &&
  sudo systemctl stop "$rb.timer"
```

需要手动回退时，先停止新服务，再启用原服务。定时器只保护本次切换，日常崩溃恢复由 systemd 负责。

```bash
sudo systemctl disable --now eai-teleimager.service
sudo systemctl enable --now teleimager.service
```

## 可选深度流

默认 G1-D 仅采集彩色图。需要深度时，在项目目录外的配置副本中设置 `head_camera.enable_depth: true`，并增加以下独立主题。请先核对 D435 支持的分辨率和链路可用带宽。

```yaml
head_rgbd_camera:
  type: rgbd
  data_format: rgbd
  enable_zmq: true
  zmq_port: 55560
  enable_webrtc: false
  color_camera: head_camera
  depth_camera: head_camera
  fps: 30
```

D435 使用一次 SDK 采集获得对齐后的两路数据。H2 可继续用独立深度节点或内嵌 `depth` 配置，按主机收帧时间配对，默认允许 100 ms 偏差，可用 `max_skew_ms` 调整。时间戳为主机时间，未做硬件级同步。RGB-D 为三段消息，包含 JSON、JPEG 和 uint16 深度数据。使用 `ImageClient.get_head_rgbd_frame()` 读取，避免使用普通 JPEG 订阅器或对多段消息开启 CONFLATE。
