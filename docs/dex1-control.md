# G1-D 双侧 Dex1-1 夹爪

在本体的 `teleop` 环境内运行。独立页面只读取 Dex1 状态并按需发布夹爪目标，不会启动整臂、底盘、遥操作录制或相机。可从 Teleop Studio 的“设备调试 → Dex1 夹爪控制”进入同一主机的 HTTPS 18091 端口。

## 硬件和通信

1. 核实左右安装、供电、标定和夹持区域。页面采用项目已有的 0 到 5.4 rad 标定范围。没有确认标定时不要执行开合。
2. G1-D 出厂软件中的 `~/unitree_eai_environment/service/dex1_1_service/bin/dex1_1_gripper_server` 负责串口转 DDS。它查找 `/dev/ttyUSB*` 和 `/dev/ttyCH343USB*`。设备可能位于另一台运行桥接服务的计算机。检查实际连接位置，避免重复启动驱动。页面不探测电机，不执行标定，不自动启动厂商驱动。
3. 如果接在本体，检查 `lsusb`、`ls -l /dev/ttyUSB* /dev/ttyCH343USB*` 和 `systemctl status dex1_gripper.service`。串口可见仍需确认是对应夹爪。驱动接通后页面会自动更新。
4. 默认 DDS 域 0、网卡 `eth0`。左右夹爪各订阅 `rt/dex1/{left,right}/state` 的 `MotorStates_`，控制时发布 `rt/dex1/{left,right}/cmd` 的 `MotorCmds_`。不能由 Dex3 接口或仿真 URDF 判断夹爪是否在线。

## 独立控制台

本体使用已装好 Unitree SDK2 Python、Cyclone DDS、aiohttp 的 `teleop` 环境和 Teleimager 的 HTTPS 证书。在本体用户下安装用户服务。

```bash
cd ~/eai-teleop-studio
mkdir -p ~/.config/systemd/user
install -m 644 systemd/eai-dex1-web.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now eai-dex1-web
systemctl --user status eai-dex1-web
```

用户服务跟随该用户的 systemd 会话运行。可在 `~/.config/eai-teleop/dex1.env` 设置 `DDS_INTERFACE`、`DEX1_HOST` 和 `DEX1_PORT`，修改后重启该服务。仅在可信机器人网络开放。首次运行生成 `~/.config/eai-teleop/dex1.key`，只允许本体用户读取，勿提交控制码。页面只在接管时发送控制码。关闭服务用 `systemctl --user disable --now eai-dex1-web`。

- **手动**　选择双侧、仅左侧或仅右侧，输入本体控制码并接管。滑块设定目标，按住执行或按住闭合、张开才发送。松开即停发。Esc 或“停止并释放控制”交还控制权。
- **XR 手柄**　在信任本体 HTTPS 证书并支持 WebXR immersive-ar 的头显中打开页面，选择 XR 手柄遥操作，接管后进入 XR。每侧按住侧握键使能，扳机越深越闭合，扳机完全松开时目标为张开。松开侧握键停发该侧指令。退出 XR 释放控制。
- **状态**　反馈超过 200 ms 视为离线。控制中超过 200 ms 未收到有效操控、反馈中断或页面断线时撤销控制权。空闲 60 秒后也需重新接管。消息使用一次性时效标识。两套入口使用同一 Linux 主机上的互斥锁，不能仲裁其他厂商客户端或其他计算机直接发出的 DDS 指令。

停发指令只表示应用停止写入 DDS。下位机可能在自身超时前继续执行最后一条指令。它不等同于硬件急停或持续保持夹持力。避免用夹爪悬吊物体做断线测试。

## 原遥操作程序

已适配的整臂机型可在设备管理选择双侧 Dex1 或仅启用一侧。手柄模式使用侧握键配合扳机，手追模式沿用拇指与食指捏合距离映射。启动前等待已选侧有效状态，超时结束。录制使用单侧一维弧度，未启用侧为空。没有发出该侧指令时用实测位置作为该帧的保持目标。

G1-D 使用上述独立夹爪入口。整臂程序仍只支持它列出的机型，不要把 G1-D 配置成 G1_29、G1_23 或 H2。此页面不发整臂指令。

## 离线回归

```bash
python -m unittest teleop_web.test_dex1 teleop_web.test_server teleop.televuer.tests.test_motion_payload
```

测试使用内存中的模拟数据，可在未接入夹爪时执行。
