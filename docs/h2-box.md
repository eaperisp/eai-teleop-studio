# H2 盒子功能与配置

## 相机管理

遥操 Web 的「H2 相机管理」对应 `teleimager-camera-capture.service` 和 `teleop/teleimager/cam_config_server.yaml`。G1、G1-D、使用独立配置文件的设备和运行 `eai-teleimager.service` 的本体请使用 [Teleimager 控制台](teleimager-profiles.md)。

1. 扫描 Orbbec 设备，将序列号分配给头部、躯干、左腕或右腕。没有设备的角色可以留空。标为 `UNKNOWN` 的角色需要重新绑定，保存时会省略未绑定的角色。
2. 为各路选择彩色格式、分辨率和帧率，按需开启 WebRTC、ZMQ 和 RGB-D。帧率默认 30 FPS，请按设备支持的模式填写。不同相机可以使用不同帧率。命令行生成器也支持按角色覆盖，例如 `--left-color-fps 15` 和 `--head-depth-fps 30`。
3. 预览生成的 YAML，确认设备、端口和录制顺序。结束遥操和采集任务后再保存。旧配置会备份到 `backups/cam_config/`。
4. 确认重启相机服务后检查各路预览。只保存文件不会重启服务。若服务用户缺少权限，页面会给出手动命令。

## Revo2 与电机

左侧 Revo2 由机械手平台（端口 18089）控制。使用本机的串口、从站地址和手部预设，确认左手已连接到指定的 Modbus 端口。在机械手平台为左手各保存一个六关节预设，英文名称分别为 `pre ning`（准备拧）和 `ning`（拧）。

在遥操页面选择 PICO 手柄，左侧选「不控制」或「橡胶手」，右侧可选「不控制」「橡胶手」或「电机」。退出手动连接后，在手部调试页开启拧开关模式。进入遥操时会执行准备姿态并检查反馈。左扳机按住执行拧动作，松开回到准备姿态。启用右侧电机时，仅右手柄控制电机。位置校准会带动手指，需单独确认。Dex1 的手柄控制与拧开关模式、电机按键控制互斥。

## 可选的手车任务接口

原有 17002 服务保持独立。[右侧任务适配器](../api/h2_unified_flip_api.py) 默认监听 `127.0.0.1:17001`，需要通过 `FLIP_ORIN_URL` 或 `--orin-url` 指定本机对应的下游地址。服务模板 [h2-unified-flip-api.service](../systemd/h2-unified-flip-api.service) 使用 `@PROJECT_ROOT@` 占位符，从 `/etc/default/h2-unified-flip-api` 读取环境变量，不随默认部署脚本启用。只有在受控网络中需要远程调用时才配置 `FLIP_HOST`，该接口自身不提供身份验证。

| 路径 | 用途 |
| --- | --- |
| `GET /task/status` | 读取任务状态、尝试次数和结果 |
| `POST /task/flip` | 下发实际动作。仅支持 `hand=right`，`task` 取 `clockwise` 或 `counterclockwise`。总尝试次数 `retries` 默认 3，范围 1 到 20 |
| `POST /task/abort` | 请求终止当前任务，需继续检查状态确认结果 |

适配器重启后不会重放中断的任务。若原任务状态未知，请先检查下游作业和设备状态。
