# 相机 Start 失败：无默认路由网络的 mDNS 配置

## 224.0.0.251 是什么

它是 mDNS 协议固定使用的 IPv4 组播地址（UDP 5353），不是机器人、路由器或额外设备的 IP，
无需在网卡上配置该地址。浏览器视频协商中的 `.local` 名称会使用它进行局域网解析。
协议定义见 [RFC 6762](https://www.rfc-editor.org/rfc/rfc6762)。

## 下次一条命令修复

在机器人终端执行，网卡选择连接浏览器的局域网接口，不要选机器人内部控制网卡：

```bash
cd /home/robot/eai-teleop-studio
sudo bash scripts/fix_webrtc_mdns.sh wlp88s0
```

脚本自动找到这张网卡当前激活的 NetworkManager 连接 UUID，检查 IPv4 和组播能力，
追加专用持久路由并即时应用，最后验证路由选择。可以重复执行，不覆盖其他静态路由，
不修改 IP 或网关，不断开 Wi-Fi，也不重启相机或遥操服务。
新设备网卡名可能不同，先查询：

```bash
nmcli -f NAME,UUID,TYPE,DEVICE connection show --active
```

修复的是本次确认的“mDNS 缺少可用路由”问题，不是所有视频故障的通用修复。

## 换 IP 或网络后的影响

- 同一网络配置仅修改机器人 IP：专用路由不含旧 IP，保留该路由即可，无需修改脚本。
- 同一配置重启或 Wi-Fi 重连：NetworkManager 会重新安装保存的路由。
- 新 Wi-Fi / 新建连接配置：旧配置的路由不会自动复制，需要对当前接口再运行一次脚本。
- 更换网卡：将命令中的网卡名换成新的浏览器侧网卡。
- AP 禁止组播、客户端隔离或跨子网访问：需要另行排查，不能保证只加路由就解决。

## 已确认的案例

2026-09-20，192.168.50.55 的 60001 首页可以打开，但 Start 后出现
`Unexpected non-whitespace character after JSON at position 4`。
相机服务日志显示 `aioice/mdns.py` 的 `IP_ADD_MEMBERSHIP` 抛出
`OSError: [Errno 19] No such device`。

该机器 Wi-Fi `expo-5g` 使用静态地址，没有默认网关，也没有 mDNS 组播路由。
浏览器发送的 ICE 候选包含 `.local` 名称，服务端初始化 mDNS 时无法选择组播接口。
`/offer` 因此返回纯文本 HTTP 500，旧页面又直接将它当作 JSON 解析。
这不表示摄像头设备丢失，也不需要给机器人控制网卡配置互联网网关。

## 诊断

```bash
ip -4 route get 224.0.0.251
nmcli -f NAME,UUID,TYPE,DEVICE connection show --active
tail -n 200 /home/robot/eai-teleop-studio/logs/app/teleimager-camera-capture.service.log
```

路由应指向连接浏览器的局域网接口，不应误指向机器人内部控制网或 Docker 网络。
仍无法连接时，继续检查局域网是否禁止组播、AP 客户端隔离、浏览器证书和防火墙；
不是所有 WebRTC 故障都由此原因导致。

## 修复当前 Wi-Fi 配置

下列 UUID 和接口仅适用于本案例；新设备或新 Wi-Fi 请先从上述命令确定实际值。

```bash
# 将专用路由保存到当前 Wi-Fi 配置，重连或重启后继续生效。
sudo nmcli connection modify b1122c9b-f33d-45ad-b9b9-b72e8bf8467a +ipv4.routes "224.0.0.251/32"

# 立即应用该路由，不断开 Wi-Fi，不修改默认网关。
sudo ip route replace 224.0.0.251/32 dev wlp88s0
ip -4 route get 224.0.0.251
```

无需重启相机服务即可重新尝试 Start；旧页面可能需要先 Stop 或刷新。
持久配置只属于这个网络连接档案，切换到另一个无网关网络后，需要为新档案配置。
这条路由不负责跨子网转发 mDNS，浏览器和机器人仍需具备可用的局域网连接。

仅当确认不再需要此路由时撤销本案例的修改：

```bash
sudo nmcli connection modify b1122c9b-f33d-45ad-b9b9-b72e8bf8467a -ipv4.routes "224.0.0.251/32"
sudo ip route del 224.0.0.251/32 dev wlp88s0
```

## 代码防护

相机页面现在检查 HTTP 状态和 SDP 响应，协商失败后关闭当前连接、恢复 Start。
后端对协商异常返回 JSON，记录异常堆栈并清理失败连接；无可用网络或 mDNS 接口时
返回 503，协商超时返回 504，避免只显示无意义的 JSON 解析错误。

回归测试（需 aiohttp，不会打开相机或控制机器人）：

```bash
python -m unittest discover -s teleop/teleimager/tests -p test_webrtc_signaling.py -v
```
