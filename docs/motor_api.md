# 电机控制 HTTP API

按本地 `teleop_web/server.py` 实现整理，2026-09-14。

## 地址与运行条件

- 服务地址：`http://<运行 teleop_web 的机器 IP>:<端口>`。
- 项目 systemd 服务使用 `18099`；直接运行模块而不指定端口时默认 `18088`。
- 机器人本机调用示例：`http://127.0.0.1:18099`。从电脑调用时将主机替换为实际机器人 IP。
- 电机后端使用 Linux SocketCAN，必须运行在可访问已启动 CAN 接口的 Linux 机器上。Windows 可以作为 HTTP 客户端，不能通过此后端直接连接 `can0`。
- 接口当前无令牌认证。POST 使用 `Content-Type: application/json`。
- 本文对应平台电机服务，与临时视频录制服务的 `18100` 端口无关。

## 接口

| 方法 | 路径 | 请求体 | 功能 |
| --- | --- | --- | --- |
| POST | `/api/motor/connect` | `{"config":{"canDevice":"can0","canId":1}}` | 保存配置并连接 CAN 接口 |
| POST | `/api/motor/config` | `{"config":{"turnSpeed":0.5,"durationSec":1,"kd":3,"torque":0}}` | 更新并保存参数，不启动运动 |
| POST | `/api/motor/control` | `{"action":"left"}` | 执行动作，可附带 `config` |
| GET | `/api/state` | 无 | 平台状态，电机数据位于 `motor_debug` |
| GET | `/api/motor/telemetry?after=0&limit=600` | 无 | 实时反馈、累计转角和带序号的历史采样 |
| POST | `/api/motor/telemetry/reset` | `{}` | 重置软件累计转角和采样历史，不修改电机零点 |

数据字段、单位、增量上报及反馈中断处理见 [电机实时数据接口](motor_telemetry_api.md)。连接后自动启动只读反馈查询，不会因此使能或启动电机。

没有单独的 `/api/motor/state`、`/api/motor/disconnect` 或 `run` 动作。

## 控制动作

| action | 行为 |
| --- | --- |
| `connect` | 与连接接口等效 |
| `enable` | 使能，等待有效反馈；反馈超时会尝试失能并返回错误 |
| `left` | 使用负速度启动定时运动，自动使能并检查初始反馈 |
| `right` | 使用正速度启动定时运动，自动使能并检查初始反馈 |
| `stop` | 中止运动并发送零目标速度命令，不等同于失能 |
| `disable` | 停止当前运动后发送失能命令 |
| `clear` / `recover` | 停止当前运动后发送清除异常命令，不自动继续运行 |
| `zero` | 发送设置零点命令，应在电机已停止且零点位置确认后调用 |

左右方向取决于安装和观察方向。`left/right` 动作优先于配置里的 `direction`。
控制接口在尚未连接时会尝试连接。显式连接仅证明 CAN socket 已建立，不代表已收到电机反馈。

## 参数

`config` 可以省略，或仅传要修改的字段；未传字段沿用服务当前值。推荐请求使用下列驼峰字段，返回值使用蛇形字段。

| 请求字段 | 返回字段 | 含义 / 范围 |
| --- | --- | --- |
| `modelId` | `model_id` | 当前型号 `dm-j4340-2ec-v11` |
| `canDevice` | `can_device` | CAN 接口，例如 `can0` |
| `canId` | `can_id` | 电机 CAN ID，0 至 2047；必须匹配设备配置 |
| `bitrate` | `bitrate` | 如 `"1000000"`；仅保存配置，不会执行系统 CAN 波特率设置 |
| `turnSpeed` | `turn_speed` | 速度大小，rad/s；取绝对值并限制到 `vmax` |
| `durationSec` | `duration_s` | 运行时长，秒；限制到 0.05 至 60 |
| `controlHz` | `control_hz` | 后端发 CAN 帧频率，Hz；限制到 5 至 200，不是 HTTP 请求频率 |
| `kd` | `kd` | 速度阻尼增益，限制到 0 至 5 |
| `torque` | `torque` | 前馈辅助转矩，Nm；限制到 `-tmax` 至 `tmax` |
| `kp` | `kp` | 参数可保存，但当前左右转动和停止均强制使用 `kp=0` |
| `pmax/vmax/tmax` | 同名 | 协议编码范围，当前为 12.5 rad / 8 rad/s / 40 Nm，应与电机协议设置一致 |

`mode` 虽可保存，但当前动作实际发送 MIT 帧，不应将它当作已经实现的电机模式切换。当前接口不提供任意目标位置控制。

注意：`torque` 不是堵转保护阈值，`tmax` 不是可独立设置的运行转矩保护。当前 `stop` 和到时停止命令仍沿用 `kd`、`torque`，因此辅助转矩非零时，零目标速度不保证电机完全无输出。需要撤销输出时使用 `disable`；下方示例明确使用 `torque=0`。

配置变化会自动写入项目 `config/motor.json`，重启后加载；可由环境变量 `XR_TELEOP_MOTOR_CONFIG` 覆盖路径。请求里临时传入的速度、时间也会保存，并非只对一次调用有效。直接编辑配置文件后需要重启后端才能加载。

## Python 调用示例

使用 Python 标准库，无需安装电机 SDK。将 `BASE` 改成后端实际地址。执行这段示例会让电机以 0.5 rad/s 左转，最多运行 1 秒，然后请求停止。

```python
import json
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE = "http://127.0.0.1:18099"

def api(path, body=None):
    request = Request(
        BASE + path,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="GET" if body is None else "POST",
    )
    try:
        with urlopen(request, timeout=5) as response:
            return json.load(response)
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc

api("/api/motor/connect", {"config": {"canDevice": "can0", "canId": 1}})
api("/api/motor/config", {"config": {
    "turnSpeed": 0.5, "durationSec": 1, "controlHz": 50, "kd": 3, "torque": 0,
}})

try:
    print(api("/api/motor/control", {"action": "left"}))
    time.sleep(1)
finally:
    api("/api/motor/control", {"action": "stop"})

print(api("/api/state")["motor_debug"])
# 右转：api("/api/motor/control", {"action": "right"})
# 清异常：api("/api/motor/control", {"action": "clear"})
# 失能：api("/api/motor/control", {"action": "disable"})
```

## 按住与松开

按下时发送一次 `left` 或 `right`；松开时发送 `stop`。调用方应保证开始请求先于停止请求到达后端；若按下请求还未完成就松开，应在它完成后再发送停止，避免反向到达导致重新运动。

当前没有无限运行、续期或心跳 API，单次动作仍受 `durationSec` 限制，最多 60 秒。不要高频重复发送 `left/right` 当作心跳，每次都会重新启动运动。客户端断开不会立即触发停止；服务正常运行时会等到设定时间到达才停止。`finally` 也不能保证网络断开时停止请求送达。

## 返回值与错误

成功的电机 POST 请求返回 `{"motor_debug": {...}}`，不是 `{"ok": true}`。读取以下字段判断实际状态：

- `connected`、`channel`、`can_device_status.is_up`：CAN 连接状态。
- `motion.running`、`motion.direction`、`motion.stop_reason`：后端运动任务状态，不等同于物理电机已转动。
- `last_feedback.velocity_rad_s`、`torque_nm`、`position_rad`、`state_code`、`received_at`：最近一次电机反馈。
- `last_error`：最近错误。
- `config`、`config_file`：生效参数及保存位置。

`GET /api/state` 返回的是缓存的最近反馈，不会主动向电机请求新反馈，应结合 `received_at` 判断数据时间。运动启动请求成功后，后台仍可能出现发送错误，应继续查询状态。

参数校验、CAN 未启动、使能无反馈等通常返回 HTTP 400，JSON 包含 `error` 和 `motor_debug`；未处理的异常返回 HTTP 500。不要只看 `connected=true` 就判断电机已使能或运行。
