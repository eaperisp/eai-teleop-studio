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
- G1-D 头部使用 RealSense SDK 序列号，腕部使用设备序列号、USB 接口和视频索引定位。不要把 SDK 序列号替换为 USB 设备号。三路均为 640×480、30 FPS。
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
