# H2 双手、声纹局放、双光云台与激光雷达调试

在机器人上使用 `xr-teleop-web.service` 提供的控制台，端口为 18099。只在可信的调试网络内访问，操作前确认没有第二位操作者。页面和 HTTP API 共用同一组设备连接。

## 重装验收

按 [部署说明](../README.md) 克隆 `feature/h2` 并安装 `teleop` 环境。在项目根目录运行以下检查。最后一条命令只启动本机测试服务并使用模拟设备，不连接真实串口。

```bash
git branch --show-current
git rev-parse HEAD
git ls-remote --heads origin refs/heads/feature/h2
python -B -m unittest teleop_web.test_inspection teleop_web.test_h2_console
```

新克隆的 HEAD 应与远端输出的提交号相同。重装前还应运行 `git status --short --untracked-files=all`，检查已修改和新增的源码。把设备配置和厂家 SDK 分开备份。尤其要保存本机的 `teleop/teleimager/cam_config_server.yaml`，不要用其他盒子的相机序列号覆盖它。

确认双手使用下述 FTDI 转接器，且服务用户属于 `robot` 组后，可用仓库里的规则恢复权限。先检查现有规则，保留本机定制项。新规则在设备重新接入时生效。

```bash
sudo install -m 0644 scripts/99-h2-revo.rules /etc/udev/rules.d/99-h2-revo.rules
sudo udevadm control --reload-rules
```

## Revo 2 双手

进入 [灵巧手调试助手](http://192.168.40.145:18099/#handDebug)，点击「连接 Revo 2 双手」。连接、读取和切换左右手均不发送姿态。页面约每 400 ms 请求一次反馈。百分比来自指位寄存器归一化，0% 为张开，100% 为闭合。三维预览展示选中手的目标姿态，首次需要下载模型。

| 对象 | FTDI 接口 | Modbus ID | 本次读到的固件 |
| --- | --- | --- | --- |
| 左手 | if00 | 126 | 1.0.22 |
| 右手 | if01 | 127 | 1.0.20 |

单侧掉线时选择「重连离线手」。该操作保留另一侧连接，重新校验掉线侧的设备身份，读取当前位置，不重放指令。切换手或离开页面会关闭实时发送。手动控制、独立手控平台 18089 和遥操共享串口。切换到其他控制方式前先断开调试连接。切换页面不会自动释放双手串口。

按 `/dev/serial/by-id/usb-FTDI_Dual_RS232-HS-ifXX-port0` 定位串口。当前主机在 `/etc/udev/rules.d/99-h2-revo.rules` 为 0403:6010、产品名 Dual RS232-HS 配置 robot 组访问。重插后检查设备名和权限。若有串口占用，先检查 `fuser -v /dev/ttyUSB*`，从原控制端释放设备。

### 串口冲突排查

2026-12-18 重装后，`/uwb_node` 和 `/ultrasound_node` 同时打开了左手端口。实测两程序没有有效的传感器数据，超声波程序在读取超时后仍会发空地图。释放二者后，串口返回了 Revo 2 左手的设备身份。若右手拇指侧摆目标为 0%，实际值保持 0.3%，页面会显示未到位的偏差。实际读数不作归零修正。

本机已给这两个外设原有的启动命令加上 `/bin/sh /opt/data/config/robot_control/h2-revo-port-guard.sh` 前缀。脚本随本仓库保存在 `tools/h2-revo-port-guard.sh`。只有配置指向 `/dev/ttyUSB0` 且该端口为 0403:6010 Dual RS232-HS 时才跳过启动，接入其他外设时应为它们配置各自的持久串口路径。

修改位置为 `/opt/data/nav_map/x_nav.yaml` 的 `x_nav.commands_config.uwb_node` 和 `/opt/data/config/robot_control/robot_control.sh` 的 ultrasound 启动行。两份修改前配置在 `/var/backups/h2-revo-20261218-1607/`。如需撤销，仅移除对应启动前缀，避免覆盖后来调整的地图和机器人配置。本次已在两个容器执行条件检查，未重启整机。重装或 OTA 后应复查启动配置。

## 其高 DES-F140

打开 [声纹与云台](http://192.168.40.145:18099/#inspection)，选择「声纹局放」并点击「开始采集」。首次先检查 SDK 版本、USB 模块数量、麦克风通道数和固件，再检查帧号是否增加。仅支持单模块，通道数需为 140。页面可查看峰值、声场、PRPD 和 SDK 返回的分类信息，下载包含 JPEG 和读数的 JSON。峰值位置是 320 × 240 声图网格坐标。无分类或无有效样本时不能判定设备无局放。

- SDK 1.1.119 位于 `~/.local/share/eai-teleop-studio/des-119`，可通过服务环境变量 `DES_SDK_ROOT` 覆盖。保留 `libmicArrSDK/<架构>-linux-gnu`、`libmicArrSDK_dependency/<架构>-linux-gnu` 和 `micArrSDKDemo/pdmodel`。动态库仅注入采集子进程。
- 若显示 0 台，检查供电、USB 数据链路、`lsusb` 插拔变化和设备访问权限。当前双串口 FTDI 用于双手。USB 未枚举时，仅凭 SDK 版本无法验证声纹模块。
- 首次现场测试要核实实际通道、帧连续性和声源方位，再用已知测试源核对 PRPD 和分类。当前未实测局放检测效果。

### H2 上的 DES-F140 USB 兼容配置

本机的 DES-F140 连接后，USB Hub 下同时出现声成像阵列（0483:5740，Acoustic imager）和配套相机（1bcf:28c4）。SDK 通过 ttyACM 串口访问阵列，通过原始 USB 节点访问相机。仅授予 video 组权限不足以打开该相机。脚本中的规则仅匹配实测的设备描述，服务使用 robot 组。插拔前先停止采集。

Linux x86_64 上，厂商 1.1.119 在读取 ttyACM 接口描述后会误读根目录下的 /product，导致系统已发现阵列而 SDK 返回 0 台。以下可选配置仅在声纹子进程中将这次读取指向相同 ttyACM 的真实 USB 产品属性。不会创建 /product，不修改 SDK、设备标识或双手驱动。厂商新版若已修复，省略此兼容库并在新目录部署 SDK。

在项目根目录用 robot 账户安装。先核对设备和服务组，再安装规则并重新接入声纹模块。

```bash
sdk_dir="${DES_SDK_ROOT:-$HOME/.local/share/eai-teleop-studio/des-119}"
cc -std=c11 -shared -fPIC -O2 -Wall -Wextra -Werror -Wl,-z,relro,-z,now scripts/des119_product.c -o "$sdk_dir/libmicArrSDK/x86_64-linux-gnu/libh2_des119_product.so"
sudo install -m 0644 scripts/99-h2-des.rules /etc/udev/rules.d/99-h2-des.rules
sudo udevadm control --reload-rules
```

点击「开始采集」后，应看到 1 台模块、140 通道、200 kHz，帧号持续增加，声场叠加可见光画面。若系统日志中同一 Hub 和两个子设备同时消失，先排查连接、供电及现场插拔，再重新开始采集。真实局放识别需另用已知工况验证。

## 瞻云 K8T-V3

安装后先核实设备地址、机芯类型和机器人到云台的路由。服务环境变量 `HEQ_K8T_IP` 默认使用 `192.168.144.64`，控制端口为 UDP 1030，视频地址为 `rtsp://192.168.144.64:558/live/single`，由 FFmpeg 拉流。本机通过 NetworkManager 的 `h2-k8t` 连接使用 `enp88s0`，本地地址为 `192.168.144.23/32`，只给云台添加 `192.168.144.64/32` 主机路由。若变更云台地址，需同时检查路由和服务环境变量。

选择「双光云台」并点击「连接云台」。先确认实时画面和控制在线。控制帧须通过 CRC，型号须为 V3，连接状态须正常。温度读数还要求测温版机芯、红外自检正常且已开启测温。只有视频时不能控制。发送后检查应答和实际回传。现场依次核对可见光、红外、分屏、姿态和参考温度，点温和区域温度须与已知参考源比对。

固件 1.0.111 上报的消息号带有 0x02 前缀，姿态和温度由系统 4 转发。已验收 1920×1080 H.264 视频、三种画面模式切换、姿态回读、红外自检和区域温度回传。预览在服务器缩放到 800 像素宽。区域温度的绝对精度、点温以及云台转动还需现场核验。若云台断电后时间回到 1970 年，可在设备没有其他控制会话时运行 `python tools/h2_k8t_time.py --sync`。脚本先核对 V3 身份和 NTP 状态。校时后检查视频左上角日期。

## Livox MID-360S

打开 [激光雷达](http://192.168.40.145:18099/#lidar) 查看俯视 XY 或侧视 XZ、回波强度与高度、帧率及 IMU 原始三轴值。可暂停显示、选半径、导出当前采样点 CSV。暂停不发指令给雷达。

- 实测雷达从 `192.168.124.120:56300` 向 `192.168.124.5:56301` 发送数据，导航服务已占用此端口。Web 服务通过 `127.0.0.1:9090` 只读订阅 `/livox/lidar` 和 `/livox/imu`，不额外启动雷达驱动，不发布控制消息。
- GET `/api/inspection/lidar` 在首次访问时建立订阅，无请求约 12 秒后自动释放。超过 1.8 秒没有新帧时清除旧数据。`hz` 依据源序号和源时间戳估算，预览经节流和抽样。`points_cm` 每行依次为 X、Y、Z（厘米）和反射强度，最多 4,200 个点。CSV 坐标为米。原始点云用于算法时应直接订阅 ROS 话题。
- `teleop` 环境需要 aiohttp 和 NumPy。坐标系取自消息头，目前为 `lidar_link`。未标定机器人外参，页面数据不可直接作为避障距离。

## API 速查

以下路径相对于 `http://192.168.40.145:18099`，POST 使用 `Content-Type: application/json`。声纹或云台停止访问约 45 秒后自动释放，建议显式停止。设备启动为异步操作，应轮询对应 GET，核对 `running`、`live`、`ready` 和 `error`。服务不生成替代硬件的模拟数据。

| 请求 | 入参或返回 |
| --- | --- |
| POST `/api/hand/connect` | `{"device_id":"brainco_revo2","transport":"h2_pair","options":{}}`，单侧离线时再次调用只补连缺失侧 |
| GET `/api/hand/feedback` | `hands.left` 和 `hands.right` 各含 `online`、`positions`、`last_state_at`、`device`。先确认两侧分别在线，检查时间戳是否更新 |
| POST `/api/hand/command` | 实际动作，字段为 `side`、`positions` 六个 0 至 1 的数、`duration_ms`。仅限现场确认运动范围后使用 |
| POST `/api/hand/stop`、`/api/hand/disconnect` | `{}`，分别用于停止动作和释放串口 |
| GET / POST `/api/inspection/acoustic` | GET 读状态和最新帧。POST `{"action":"start","low":20,"high":50,"range":6,"mains":50}` 或 `{"action":"stop"}`。频带单位为 kHz，动态范围为 dB，工频为 Hz |
| GET / POST `/api/inspection/gimbal` | GET 读视频及遥测。POST 使用 `start`、`stop`，或在控制在线时选择下列 action |

云台可用的 action 包括 `mode`（mode 为 visible、thermal 或 split），`aim`（pitch、yaw，单位为度，会引起运动），`measure`（enable 布尔值），`gain`（gain 为 0、1、2），`point`（x、y），`area`（中心 x、y 和 width、height）。热区使用 1080p 坐标，X 为 320–1599，Y 为 28–1051。控制应答超时后先核对设备实际状态。

## 复测

在项目根目录的 teleop 环境执行 `python -m unittest teleop_web.test_inspection`。该组覆盖双串口路由和单侧重连、UDP 回环、CRC、热成像状态门控、声图解析和采集进程清理。固件协议依据 HEQ V1.4.56。回环和构造帧只验证软件逻辑，不能代替实机验收。
