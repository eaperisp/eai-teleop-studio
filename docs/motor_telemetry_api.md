# 电机实时数据接口

适用于本项目 `teleop_web.server`，与调试助手共用端口，机器人通常为 `18099`。
部署新版代码后生效。本文不表示任何服务器已经部署。

## 采集方式

- 点击“连接电机”后，后台建立独立 SocketCAN 监听通道，不使能、不旋转电机。
- 通过只读寄存器查询获取该电机的 Master ID 和 P_MAX / V_MAX / T_MAX。
- 使用厂家只读状态查询 `0x7FF / 0xCC`，约 20 Hz；也接收运动期间反馈。
- 与控制连接使用不同 socket，各自接收帧副本，不抢走控制 socket 的反馈。
- 本机回环帧、参数回复、错误帧及不匹配的反馈不作为运动数据。
- 量程未读全时保持 `waiting`，不会使用默认量程伪造有效测量。
- `range_mismatch` 非空说明页面控制配置与电机量程不一致，需要核对；监测不会自动修改控制参数。
- 采集依赖电机固件支持以上查询。无反馈仍需排查硬件/协议，不代表电机已经停止。

## GET /api/motor/telemetry

实时快照和增量采样，JSON 响应，`Cache-Control: no-store`。

```bash
curl 'http://ROBOT_IP:18099/api/motor/telemetry?after=0&limit=600'
```

| 查询参数 | 默认值 | 含义 |
| --- | --- | --- |
| `after` | 0 | 返回 sequence 大于此值的样本，非负整数 |
| `limit` | 600 | 最多返回多少条，0 到 2000；0 只取快照 |

### 响应字段

| 字段 | 含义 |
| --- | --- |
| `schema_version` | 当前为 1 |
| `stream_id` | 本轮计量标识；连接、重连、重新计量等会变化 |
| `channel`, `motor_id` | 采集对象 |
| `connected` | 监听通道是否打开，不代表电机在线 |
| `valid` | 最近 500 ms 内是否收到有效反馈且监听通道仍打开 |
| `status` | `offline` / `waiting` / `live` / `stale` |
| `feedback_age_ms` | 最近反馈距离现在的时间，未收到时为 null |
| `error` | 监听错误信息 |
| `device_ranges` | 已读取的电机 Master ID、位置/速度/扭矩换算范围 |
| `range_mismatch` | 与控制配置不一致的量程字段 |
| `latest` | 最近一次反馈，未收到为 null；失效后保留旧值但 valid=false |
| `samples` | 按 sequence 递增排列的采样记录 |
| `next_sequence` | 本批最后一条的游标；无记录时保持传入 after |
| `latest_sequence`, `oldest_sequence` | 缓存中最新/最早游标 |
| `has_more` | 是否还有后续样本，true 时应继续拉取 |
| `history_lost` | 游标落后于缓存，部分历史已丢失 |

### 每条采样数据

| 字段 | 单位/含义 |
| --- | --- |
| `sequence` | 同一 stream_id 内递增序号 |
| `timestamp_ms` | 服务器接收反馈的 Unix 毫秒时间，不是电机内部采样时间 |
| `position_rad` | 电机反馈位置，rad |
| `velocity_rad_s` | 电机实际反馈速度，rad/s |
| `torque_nm` | 按电机 T_MAX 换算的反馈扭矩，Nm；不等于校准后的螺丝端扭矩 |
| `accumulated_angle_rad` | 反馈速度积分得到的有符号累计转角，rad |
| `accumulated_turns` | 有符号累计圈数，转角 / (2*pi) |
| `travel_angle_rad` | 按绝对速度积分的总行程估计，往返不相抵消 |
| `angle_valid` | 累计角是否完整；断线后 false，不可用来判成功 |
| `segment` | 连续反馈片段编号；数据缺口后加 1 |
| `state_code` | 电机原始状态码，0=失能，1=使能，其他故障码需按型号手册判断 |
| `mos_temp_c`, `motor_temp_c` | 温度反馈，摄氏度 |

## 累计转角的含义

`angle_source=feedback_velocity_trapezoidal_integration`，不是目标速度积分，也不是绝对编码器多圈计数。
第一条有效反馈作为计量起点，随后使用实际反馈速度与单调时钟时间差做梯形积分。
角度正负与电机反馈方向一致，不因页面选择“左转”自动改符号。
未额外换算工具传动比；存在采样、速度测量和积分误差，不能作为紧固质量的单独验收依据。

为避免速度 12 位量化导致静止漂移，积分时对半个速度量化步长附近的读数置零，
阈值见 `integration_deadband_rad_s`。原始速度上报值仍保留，不伪装成测得精确零速。

反馈间隔超过 500 ms 时不填补该区间的角度。后续实时速度和扭矩可恢复有效，
但累计角 `angle_valid` 继续为 false，直到重新计量或重连。
API 轮询延迟不影响后台采集；断电、服务退出则会中断。

## POST /api/motor/telemetry/reset

```bash
curl -X POST 'http://ROBOT_IP:18099/api/motor/telemetry/reset' \
  -H 'Content-Type: application/json' -d '{}'
```

开始新的软件计量：更换 stream_id、清空内存曲线、累计角归零。
不会发送运动、使能、停止或硬件零点命令。该动作影响所有读取此服务的客户端。
原有“设置零点”是硬件命令，两者不同。

## 对接上报

接口供外部系统主动拉取，没有未经配置就向第三方地址推送数据。
建议每 100 到 250 ms 增量拉取，持久化成功后再提交自己的游标。

1. 首次请求 after=0，保存 stream_id。
2. 后续以返回的 next_sequence 作为 after；has_more=true 时立即继续读取。
3. stream_id 改变时，将 after 重置为 0 并重新拉取。
4. 以 `(stream_id, sequence)` 去重，支持请求重试；不要把新一轮记录拼接为原来的连续曲线。
5. history_lost=true 时记录缺口，不能当作完整任务数据。
6. 使用 latest 前检查 valid；使用累计角再检查 latest.angle_valid。

示例：只取最新测量，方便业务系统上报：

```python
import json
from urllib.request import urlopen

url = "http://ROBOT_IP:18099/api/motor/telemetry?limit=0"
with urlopen(url, timeout=3) as response:
    data = json.load(response)
if data["valid"] and data["latest"] is not None:
    sample = data["latest"]
    report = {"stream_id": data["stream_id"], "motor_id": data["motor_id"], **sample}
    print(json.dumps(report, ensure_ascii=False))
else:
    print("No fresh motor feedback:", data["status"])
```

## 页面与保存范围

- 页面每 250 ms 拉取，显示最近 60 秒曲线。
- 后台记录最多约 50 Hz，内存环形缓存最多 15000 条；不是永久存储。
- CSV 导出当前浏览器已获取的最近最多 3000 条，原始单位为 rad、rad/s、Nm。
- 页面累计角读数换算为度；API 仍使用 rad。
- 切换页面后后台继续采集，曲线页面返回时通过游标补取。
- 服务重启清空历史；需要完整任务记录的上报系统必须持续拉取并自行落盘。
- 本接口沿用平台现有访问控制，仅应开放在受信网络，不直接暴露公网。

## 部署与验证

本功能涉及 `teleop_web/server.py`、`teleop_web/motor_telemetry.py`、
`teleop_web/static/index.html`、`teleop_web/static/motor-telemetry.js`、
`teleop_web/static/motor-telemetry.css`，不能仅同步旧的三个页面文件。

停用正在执行的控制任务并按项目部署流程重启网页服务后，连接电机，
先检查只读反馈与量程一致性，再进行受控、低风险的实物验证。
此功能提供监测与数据接口，不新增自动紧固判定或独立硬件安全保护。
