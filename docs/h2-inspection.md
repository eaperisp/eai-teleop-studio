# H2 双手、声纹局放与双光云台调试

在机器人上使用 `xr-teleop-web.service` 提供的控制台，端口为 18099。只在可信的调试网络内访问，操作前确认没有第二位操作者。页面和 HTTP API 共用同一组设备连接。

## Revo 2 双手

进入 [灵巧手调试助手](http://192.168.40.145:18099/#handDebug)，点击「连接 Revo 2 双手」。连接、读取和切换左右手均不发送姿态。页面约每 400 ms 请求一次反馈。百分比来自指位寄存器归一化，0% 为张开，100% 为闭合。三维预览展示选中手的目标姿态，首次需要下载模型。

| 对象 | FTDI 接口 | Modbus ID | 本次读到的固件 |
| --- | --- | --- | --- |
| 左手 | if00 | 126 | 1.0.22 |
| 右手 | if01 | 127 | 1.0.20 |

单侧掉线时选择「重连离线手」。该操作保留另一侧连接，重新校验掉线侧的设备身份，读取当前位置，不重放指令。切换手或离开页面会关闭实时发送。手动控制、独立手控平台 18089 和遥操共享串口。切换到其他控制方式前先断开调试连接。切换页面不会自动释放双手串口。

按 `/dev/serial/by-id/usb-FTDI_Dual_RS232-HS-ifXX-port0` 定位串口。当前主机在 `/etc/udev/rules.d/99-h2-revo.rules` 为 0403:6010、产品名 Dual RS232-HS 配置 robot 组访问。重插后检查设备名和权限。若有串口占用，先检查 `fuser -v /dev/ttyUSB*`，从原控制端释放设备。

## 其高 DES-F140

打开 [声纹与云台](http://192.168.40.145:18099/#inspection)，选择「声纹局放」并点击「开始采集」。首次先检查 SDK 版本、USB 模块数量、麦克风通道数和固件，再检查帧号是否增加。仅支持单模块，通道数需为 140。页面可查看峰值、声场、PRPD 和 SDK 返回的分类信息，下载包含 JPEG 和读数的 JSON。峰值位置是 320 × 240 声图网格坐标。无分类或无有效样本时不能判定设备无局放。

- SDK 1.1.119 位于 `~/.local/share/eai-teleop-studio/des-119`，可通过服务环境变量 `DES_SDK_ROOT` 覆盖。保留 `libmicArrSDK/<架构>-linux-gnu`、`libmicArrSDK_dependency/<架构>-linux-gnu` 和 `micArrSDKDemo/pdmodel`。动态库仅注入采集子进程。
- 若显示 0 台，检查供电、USB 数据链路、`lsusb` 插拔变化和设备访问权限。当前双串口 FTDI 用于双手。USB 未枚举时，仅凭 SDK 版本无法验证声纹模块。
- 首次现场测试要核实实际通道、帧连续性和声源方位，再用已知测试源核对 PRPD 和分类。当前未实测局放检测效果。

## 瞻云 K8T-V3

安装后先核实设备地址、机芯类型和机器人到云台的路由。服务环境变量 `HEQ_K8T_IP` 默认使用 `192.168.144.64`，控制端口为 UDP 1030，视频地址为 `rtsp://192.168.144.64:558/live/single`，由 FFmpeg 拉流。安装前本机未配置该地址所在的直连网段。

选择「双光云台」并点击「连接云台」。先确认实时画面和控制在线。控制帧须通过 CRC，型号须为 V3，连接状态须正常。温度读数还要求测温版机芯、红外自检正常且已开启测温。只有视频时不能控制。发送后检查应答和实际回传。现场依次核对可见光、红外、分屏、姿态和参考温度，点温和区域温度须与已知参考源比对。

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
