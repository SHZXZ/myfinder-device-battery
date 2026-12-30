# MyFinder Device Battery 安卓适配可行性评估

> **基线**：v2.4.3（本地只读快照 `work/myfinder-device-battery-3737e2d2/`，`release.json` = 2.4.3）。  
> **日期**：2026-12-30  
> **方法**：逐项阅读源码并核对行号；Android 平台限制只引用公开官方文档 / AOSP 源码。未登录、未连接任何账号、未修改任何被追踪文件；统计数据由脚本从快照直接计算。  
> **读者**：维护者、协作方（hhh 的 Pickle）与后续实现者。

---

## 0. 结论（TL;DR）

| 路线 | 结论 | 一句话依据 |
|---|---|---|
| **A. 安卓只读伴侣看板**（PC 采集，手机看） | **推荐，作为 Phase 1 MVP** | 引擎已把所有电量数据以 NDJSON 交给 C# 宿主（`engine/server.py:2242-2248`），宿主已有脱敏快照构建器（`LocalApiServer.cs:1793`）；**不需要改 engine**，只需在宿主新增一个「默认关闭、独立端口、TLS + 配对」的局域网桥，并把现有完整快照裁成最小投影。 |
| **B. Windows 桥 + 安卓双向/通知** | **可选，Phase 2 在 A 的已配对通道上叠加** | 宿主已有完整的低电量分级、滞回和微事件（`BatteryNotifier.cs:44-53`、`LocalApiServer.cs:1828-1836`），但现有 Webhook 只允许**公网 HTTPS**、明确拦截私网 IP（`WebhookNotifier.cs:17-42, 65-77`），不能直接推到局域网手机；手机电量回传则已有 Phone Link 只读路径（`phone_link.py:63-71, 243`）。 |
| **C. 安卓端独立采集**（BLE GATT / Classic / USB OTG） | **不推荐作为主线，只能做窄场景实验** | 静态索引 1308 个设备 ID 中 1299 个（**99.3%**）依赖 Windows HID 报告（`known_ids.py --json`）；经典蓝牙 HFP 电量没有第三方可用的公开 API（AOSP `BluetoothDevice.getBatteryLevel()` 为 `@SystemApi` / 隐藏接口）；2.4G 接收器不可移植到手机；仅 BLE GATT `0x180F` 与厂商 BLE 广播子集可行。 |

**三条硬结论**

1. **engine 没有网络面**：`engine/server.py:1-7` 明确 "No GUI, socket, updater or persistent service"；它只通过 stdin/stdout 与 C# 宿主通信（`GenericBattery.cs:827`）。宿主唯一的 HTTP 服务 `LocalApiServer` 只绑 `127.0.0.1`（`LocalApiServer.cs:203`）、校验 Host（`:1001`）、拒绝任何带 `Origin` 的请求（`:614`）。安卓既连不上，也拿不到 `api-session.json` 里的令牌。
2. **覆盖率极度偏 Windows HID**：134 个读取器（`PROVIDERS` 133 项 + `standard_hid`，`server.py:47-161, 1895`）、71 个声明式方案族、331 条方案族型号行、1308 条静态索引设备——其中 99.3% 是 USB / 2.4G 接收器的 HID 报告（feature / output / listen），这是 Windows `hidapi` + `HidP_GetCaps` 生态，不是 Android 能复用的能力。
3. **不要为了安卓削弱现有不变量**：`LocalApiServer` 的「永不绑定非环回」「拒绝 Origin」「令牌仅本机用户可读」是文档化红线（`docs/local-api.md:12, 51, 58`；`docs/privacy.md:34`）。安卓接入必须在宿主侧**新建**受控监听面，而不是把 `LocalApiServer` 改成 `0.0.0.0`。

---

## 1. 现状架构与耦合清单

### 1.1 进程与 IPC 拓扑

```
┌──────────────────────────── Windows 10/11 x64 ────────────────────────────┐
│  AtkMouseBattery.exe (C# WinForms, .NET Framework 4.x)                     │
│   ├─ TrayApp / ControlCenter / BatteryNotifier / WebhookNotifier           │
│   ├─ GenericBatteryWorker ──stdin/stdout NDJSON──► python.exe server.py    │
│   │      (CREATE_NO_WINDOW + Job Object kill-on-close)   (engine manager)  │
│   │                                                   ├─ ReaderProcess #1  │
│   │                                                   └─ ReaderProcess #2  │
│   ├─ HidBattery / HeadsetBattery（2 个原生 C# HID 读取器，绕过 engine）     │
│   ├─ LocalApiServer 线程：127.0.0.1:<port>  JSON-RPC 2.0 + SSE（默认关）   │
│   └─ 皮肤插件 MyFinderSkinWidget.exe（独立进程，读 api-session.json）      │
└───────────────────────────────────────────────────────────────────────────┘
```

| 组件 | 语言 / 运行时 | 平台 | 证据 |
|---|---|---|---|
| 宿主 + UI + 通知 + 本地 API | C# / .NET Framework 4.x WinForms | Windows only | `docs/architecture-and-workflow.md:13-31`、`scripts/src/Overlays/LocalApiServer.cs:1-27` |
| 引擎管理器 `BatteryEngine` | Python 3.14（打包精简 CPython） | 目前仅经宿主拉起 | `engine/server.py:1888`、`GenericBattery.cs:827`、`docs/architecture-and-workflow.md:28` |
| 读取子进程 ×2 | Python | 同上；Windows Job 终止整棵进程树 | `engine/server.py:1950`、`engine/isolation.py:1-7, 60-88` |
| 蓝牙原生桥 `MyFinderBtBridge.exe` | C# / .NET 4.8，运行时反射 WinRT | Windows only | `scripts/bt-bridge/MyFinderBtBridge.cs:1-16, 105-135` |
| 蓝牙 PowerShell 兜底 | PowerShell 5.1 内嵌脚本 | Windows only | `engine/providers/bluetooth.py:253-473, 773-787` |
| AirPods 被动 BLE 扫描 | Python ctypes 调 WinRT COM（进程内） | Windows only | `engine/providers/airpods_ble.py:669-823` |
| 本地只读 API | C# `TcpListener` + 手写 HTTP | 仅 `127.0.0.1` | `LocalApiServer.cs:203`、`docs/local-api.md:9-33` |

**引擎 IPC 契约（宿主 ⇄ 管理器，逐行 JSON，UTF-8）**

- 拉起：`python.exe -I -B -u engine\server.py [--package-smoke] [--device-pack <path>] --probe-families on|off`（`GenericBattery.cs:827`）；`--once` 时只打印一份快照即退出（`engine/server.py:3704-3706`）。
- 行上限 256 KiB（`STDIN_LINE_LIMIT`，`engine/server.py:945`）；stdout 每行一份 JSON。
- 管理命令（`engine/server.py:3722-3802`）：`poll`、`set_dpi`、`set_control`、`ready`、`hotplug_sync`、`family_memory`（`get/set/disable/enable`）、`set_fullscreen_freeze`（单向、无回复）、`exit`。未知 `command` 直接忽略（`:3746-3747`）。
- 命令可带：`requestId`、`generation`、`deviceId` / `physicalId`（互斥）、`force`、`manualRead` / `manualRefresh`、`readDpi`、`skipIdlePhysicalIds`、`pausedPhysicalIds`、`allowReadWithVendorApp`、`fullscreenFrozen` / `freezeGeneration`。
- 子进程命令（`engine/server.py:1515-1745`）：`{"action": "topology"|"query"|"smoke"|..., "sequence": n, ...}`；回复必须回显 `sequence`，否则丢弃（`engine/isolation.py:223-239`）。
- 公开快照（schema 2）顶层键（`engine/server.py:2242-2248`）：`schema, requestId, generation, complete, ready, devicePack, devices, nativeMousePresent, unadapted, suppressed, providerCount, errors, importedProviderCount, health, checkedAtUtc, packageSmoke, probeFamilies, familyMemory`；`hotplug_sync` 还会附加 `hotplug` / `settleRepollMs` / `fullscreenDeferred`（`:3610-3620`）。
- 单设备公开字段（`normalise()`，`engine/server.py:1258-1291`）：`id`（`device-` + sha256 前 24 位，`:387-388`）、`legacyId`、`physicalId`、`unitId`、`name`、`kind`、`percent`、`charging`、`chargingKnown`、`online`、`connectionState`、`fresh`、`approximate`、`provider`、`familyProbe`、`canDisable`、`buds`、`transport`（`USB / 2.4G` / `Bluetooth` / `Phone Link`，`:1253-1257`）、`confirmedAtUtc`、`measuredAtUtc`、`queriedAtUtc`、`connectionCheckedAtUtc`、`chargingCheckedAtUtc`、`sourceQuality`、`verificationLevel`、`verificationLabel`、`measurementState`、`refreshScope`、`dpi`、`controls`，以及条件字段 `unconfirmed`、`modelSource / packVersion / modelReference`、`packControlOps`；随后 `_snapshot()` 再补 `vendorId` / `productId`（唯一型号时，`:2196-2201`）。

**宿主对外面：`LocalApiServer`（现有唯一 HTTP 入口）**

| 项目 | 事实 | 证据 |
|---|---|---|
| 监听 | `new TcpListener(IPAddress.Loopback, port)`，端口 0 = 自动 | `LocalApiServer.cs:203`；`docs/local-api.md:11-12` |
| 启用 | 默认关闭；控制中心手动开启；启动桌面皮肤插件时会自动开启 | `docs/privacy.md:34`、`DeviceSettings.cs:81-92` |
| 令牌 | 每次启动 256-bit 随机 Bearer，常量时间比较；写入 `%LocalAppData%\MyFinderDeviceBattery\api-session.json`（仅当前用户 ACL） | `LocalApiServer.cs:483-512, 629-637`；`docs/local-api.md:12-14` |
| 请求防御 | Host 白名单（`127.0.0.1` / `localhost`）；**任何 `Origin` 头 → 403**；URL 查询串 token/auth/key → 400；Header 8 KiB / Body 16 KiB / 5 s 读超时 | `LocalApiServer.cs:614-637, 1001`；`docs/local-api.md:34-46` |
| 配额 | 并发连接 8、SSE 订阅 4、每 SSE 队列 4 帧 | `LocalApiServer.cs:51-54` |
| RPC | 仅 `POST /rpc`：`ping`、`getSnapshot`、`listDevices` | `LocalApiServer.cs:966-974`；`docs/local-api.md:62-201` |
| 事件 | `GET /events` SSE：`snapshot`（首帧 + 变化时）、`micro_event`（`device_connected` / `device_disconnected` / `charging_started` / `battery_full` / `first_adapted`）、15 s keepalive | `LocalApiServer.cs:1668-1672, 1828-1836`；`docs/local-api.md:203-226` |
| 实际快照版本 | `contractVersion: 6`，含 `capabilities`、`safeTopInsetPx`、`visualPreferences`（含 `themeMode/resolvedTheme/highContrast/reducedMotion/showDevicePhotos`）、`supporterSession`、`audioControlAuthorized`、`audioAuthEpoch`、`audio`；设备含 `imageRevision`、可选 `dpi.current` | `LocalApiServer.cs:1793-1945` |
| 额外 `/api/v1/*` | `audio-action`（唯一写操作：`mute_toggle`/`mic_mute_toggle`/`set_volume`；只读会话令牌在此端点一律被拒 403，必须改用**独立**的 `audioToken`，而 `audioToken` 也只在该端点有效，且音频控制默认关闭）、`device-image-path`（返回本机图片绝对路径）、`verify-ticket` | `LocalApiServer.cs:48-50, 692-792` |

> ⚠️ `docs/local-api.md` 只记录了旧子集（无 `contractVersion`、`supporterSession`、`audio`、`/api/v1/*`），且示例 `id` 仍写 `mouse:atk-f1`，与 `server.py:387-388` 的 `device-<24hex>` 不一致——见附录 A1。

---

### 1.2 Windows 专属 API 耦合清单

| 能力 | 使用位置 | Windows 机制 | 安卓替代 / 缺口 |
|---|---|---|---|
| HID 设备枚举（不打开设备） | `engine/providers/hidlist.py:65-115`（`CM_Get_Device_Interface_List_SizeW/ListW`，GUID `4D1E55B2-…`），`:40-56` | `cfgmgr32.dll` | 无等价物；Android 枚举需 `UsbManager`（仅 USB，不含蓝牙 HID 枚举细节）或 BLE 扫描 |
| HID 报告长度/能力证明 | `engine/topology.py:526-608`（`hid.dll HidP_GetCaps` + `CreateFileW`）；`engine/battery_hid.py:210-353`（描述符解析） | `hid.dll` | Android 需自行解析 USB HID 报告描述符（`UsbDeviceConnection` 原始传输），无现成库可复用 |
| HID 读写（feature/output/listen） | 129 个 provider 导入 `hid_guard`/`battery_hid`/`hidlist`（脚本统计）；统一入口 `hid_guard.open_device()`（`engine/hid_guard.py:1-27`）；方案族 `providers/families.py:204, 332` | `hidapi`（Python 扩展） | 仅 USB-OTG 可行；蓝牙/2.4G 接收器必须插在手机上加 OTG 才能访问 |
| HID 写防火墙（Tier 0/1/2） | `engine/hid_guard.py:52-86`（`PASSIVE_READ_ONLY_PROVIDERS` 20 个；`SYSTEM_NON_HID_PROVIDERS` 7 个；`WriteTier`） | 纯 Python 策略层，但语义绑定 HID 报告 | 若安卓端独立采集将完全绕开这层防火墙；这是方向 C 的安全回归 |
| USB 父设备拓扑 | `engine/topology.py:42-90, 490+`（`setupapi` + `cfgmgr32` `CM_Get_Parent`） | `setupapi.dll`、`cfgmgr32.dll` | 无等价物 |
| 读取子进程终止 | `engine/isolation.py:60-88`（`CreateJobObjectW` + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）；宿主侧 `GenericBattery.cs:801-825` | `kernel32` Job Object | 进程模型本身是桌面架构，不适用于 Android App |
| 蓝牙电池（系统属性） | `engine/providers/bluetooth.py:137-216`（`CM_Get_DevNode_PropertyW` 读 `DEVPKEY_Bluetooth_Battery` / `Connection`；`K_BAT`/`K_CONN` 定义 `:35-37`） | `cfgmgr32` PnP 属性 | Android 无公开等价 API（见 §2.3） |
| 蓝牙连接状态 + BLE GATT `0x180F` | 原生桥 `scripts/bt-bridge/MyFinderBtBridge.cs:105-235`（`BluetoothDevice` / `BluetoothLEDevice.FromBluetoothAddressAsync`、`GetGattServicesForUuidAsync(Battery)`、`ReadValueAsync`）；PowerShell 兜底 `bluetooth.py:253-395`；离线轮询 `:789-1015` | WinRT | Android 仅 GATT 可做（`BluetoothGatt`），Classic 连接状态可查但电量不可得 |
| 蓝牙常驻监听 | `bluetooth.py:447-473`（WATCH_SCRIPT，2 s 轮询）与 `:1024-1270`（`BluetoothWatcher`，原生桥 `--serve --ppid` 心跳 60 s） | PowerShell / C# EXE | Android 需前台服务，受 Doze 限制 |
| Bluetooth 连接状态降级 | `bluetooth.py:35-37`（`{83DA6326-…} 15`，注释注明会闪烁） | PnP 属性 | — |
| 串口（USB CDC）读电量 | `atk_n9_serial.py:1-27`（ATK N9 Ultra，9600 8N1）、`sony_inzone_h9.py:1-27`（115200/460800）、`razer_kraken_v3pro.py:1-25`（9600） | `setupapi` 枚举 `GUID_DEVINTERFACE_COMPORT` + `kernel32` `CreateFileW`/`DCB` | Android 可用 `UsbManager` + `UsbSerial` 类库重写，但每型号协议、权限弹窗与供电都要重做 |
| 内核 DeviceIoControl | `misiom_scorpio.py:62-80`（`\?\usb#vid_…` 打开 + IOCTL）、`saitek_rat9.py:67-85`（Saitek SST 接口 GUID） | `kernel32` | 无 |
| XInput | `engine/providers/xinput.py:44`（`xinput1_4.dll`） | Windows 专用 DLL | Android 手柄由系统 Input API 管理，不提供电量百分比 |
| WinRT 被动 BLE 广播 | `engine/providers/airpods_ble.py:669-823`（`combase.dll RoActivateInstance("…BluetoothLEAdvertisementWatcher")`，手写 vtable）；`blackshark_joybuds_ble.py:1-20` 复用 | WinRT COM | Android `BluetoothLeScanner` 可收 manufacturer data（见 §2.3） |
| 进程名共存检查 | `engine/families/processes.py:36-68`（`CreateToolhelp32Snapshot`）；`darkrim_headset.py:143+` | `kernel32` | Android 可读已安装包/无障碍，但语义不同 |
| Phone Link 手机电量 | `engine/providers/phone_link.py:63-71, 182-306`（读 `%LOCALAPPDATA%\Packages\Microsoft.YourPhone_8wekyb3d8bbwe\LocalState\StartMenu\StartMenuCompanion.json`，30 分钟过期 `:34, 222`） | 本机文件 + Microsoft Phone Link | Android 侧无 Phone Link 等价输出；若要回传需自建通道 |
| 会话文件 ACL | `LocalApiServer.cs:483-543`（`WriteProtectedSessionFile` + 符号链接/联接点检查） | NTFS DACL + `GetFinalPathNameByHandleW` | Android 用 Keystore / app-private 存储 |
| 两家原生 C# 读取器 | `HidBattery.cs:85+`（ATK A9 Air+ `373B:1278`）、`HeadsetBattery.cs:27+`（HyperX Cloud Alpha Wireless `03F0:098D`）；`NATIVE` 集合 `server.py:268` | 直接 `CreateFile`/`ReadFile`/`WriteFile` | **不在 engine 中**；安卓方案 C 还要单独重写这两家 |
| 数据目录 / DPAPI | `docs/privacy.md:5-16`（`%LOCALAPPDATA%`、`feedback-v1.dat` DPAPI） | Windows DPAPI | Android 用 Keystore/EncryptedSharedPreferences |

---

### 1.3 设备覆盖构成（实测统计，基线 3737e2d2）

统计方法：解析 `engine/server.py:PROVIDERS`、`engine/families/builtin/*.json`，并运行只读离线索引 `python3 -I engine/known_ids.py --json`。

**汇总**

| 指标 | 数值 | 来源 |
|---|---|---|
| 已注册读取器 | **134**（`PROVIDERS` 133 + `standard_hid`） | `server.py:47-161, 1895`；`compatibility.json:readers` = 134 |
| 声明式方案族 | **71**（全部 `verificationLevel: C`） | `engine/families/builtin/*.json`；`compatibility.json:builtinFamilies` = 71 |
| 方案族型号行 | **331**（mouse 158 / keyboard 123 / headset 45） | JSON 合计 |
| 方案族进静态索引 | 326 条（331 条原始行中 330 条唯一；其中 4 条为共享接收器 ID，被 `known_ids.py:131-136` 的 `SHARED_UNINDEXED` 排除） | `known_ids.py --json` |
| 静态索引设备 | **1308** 条、135 个 VID（mouse 731 / headset 219 / keyboard 214 / gamepad 120 / device 24） | `known_ids.py --json` |
| 动态、无静态 ID 的读取器 | 4 个：`bluetooth`、`xinput`、`airpods_ble`、`phone_link` | `known_ids.py` 的 `unparsed` |
| 方案族传输方式 | output 51 / feature 15 / listen 11（其中**仅 listen** 5 个：`aula_g9`、`durgod_k330w_passive`、`incott_8k_passive`、`leobog_gm5_se`、`sony_pulse3d_passive`） | JSON 统计；`compatibility.json:builtinFamilies[].transports` |
| 整品牌试读族 | 20 个（`probeVendorIds`） | JSON 统计 |
| 厂商软件共存让路 | 58 个方案族声明 `standAsideFor` | JSON 统计 |
| 被动只读读取器（永不允许写） | 20 个 | `hid_guard.py:52-75` |

**按总线 / 访问方式分类（读取器维度，合计 133 个已注册项；`standard_hid` 另计 1 个）**

| 类别 | 数量 | 具体读取器 | 静态索引 ID | Android 可否复用 |
|---|---|---:|---:|---|
| **A. HID 报告 I/O**（USB 有线 / 2.4G 接收器，hidapi feature / output / input） | **123** | 123 个已注册 provider（含 `families`（封装 71 份方案族）与 `driver_queries`；`rapoo_mt560` 经 `rapoo` 继承实现） | **1299**（占 **99.3%**） | 仅 USB-OTG 可重写；不可直接复用 |
| B. 标准 HID 描述符电量字段 | 1（`standard_hid`） | `engine/standardhid.py` | —（运行时匹配） | 仅 USB-OTG |
| C. HID 枚举（查接收器在否）+ WinRT BLE 广播 | 1 | `blackshark_joybuds_ble` | 0 | 需 HID 枚举 + BLE 扫描 |
| D. USB CDC 串口 | 3 | `atk_n9_serial`、`sony_inzone_h9`、`razer_kraken_v3pro` | 6 | 需 OTG + 串口重写 |
| E. 内核 IOCTL | 2 | `misiom_scorpio`、`saitek_rat9` | 3 | 不可 |
| F. 系统蓝牙 PnP 属性 + WinRT 连接态 + GATT `0x180F` 兜底 | 1 | `bluetooth` | 动态 | Android 仅 GATT 部分可达 |
| G. XInput | 1 | `xinput` | 动态 | 无电量等价 |
| H. WinRT 被动 BLE 广播（厂商自定义 manufacturer data） | 1 | `airpods_ble`（Apple Continuity `0x004C` TLV `0x07`） | 动态 | 可行但需按厂商写解析 |
| I. 本机文件（Phone Link） | 1 | `phone_link` | 动态 | 仅 PC 端存在 |

> 结论：**按静态设备 ID 计，99.3% 的设备依赖 Windows HID 栈**；按读取器个数计 124/134（92.5%）走 HID 报告/描述符。安卓端独立采集的可行上限是三小块：BLE GATT `0x180F`、少数厂商 BLE 广播（AirPods、Black Shark 等）、以及 USB-OTG 下的串口/ HID 设备——且后两者要求设备物理插到手机。

补充说明（Bluetooth 覆盖的真实边界）：
- `bluetooth.py` 本身**不建立任何蓝牙连接**：它读 Windows 已填好的 PnP 属性 `DEVPKEY_Bluetooth_Battery`（`bluetooth.py:1-15, 35-37, 200-215`）；`GATT 0x180F` 只是「PnP 没有电量属性时的 CE 兜底」，且仅在 `allowGatt=true` 的完整快照轮次尝试（`MyFinderBtBridge.cs:216-235, 278`）。Windows 经典耳机/HFP 的电量来自 Windows 蓝牙栈（HFP 电池指示）写入的系统属性，不是本项目的协议成果。

---

### 1.4 现有模块对安卓适配的约束

| 模块 | 现状 | 对安卓的约束 |
|---|---|---|
| `engine/providers/phone_link.py` | 纯只读解析 `StartMenuCompanion.json`；只认 zh-CN / en-US / ja-JP 三种 localized 后缀（`:38-42, 82-122`）；卡片 mtime 超过 1800 s 即 `percent=None`（`:34, 222-236`）；`kind="phone"`、`transport="Phone Link"`（`server.py:1253-1255`） | 想要「手机电量上 PC」，现成路径只依赖 Microsoft Phone Link（PC + 手机都装并配对）；区域语言不在三种之内会被丢弃；不能反向推送 |
| `engine/device_pack.py` | 不可变、严格校验的快照；签名由宿主负责（`:1-8`）；`MAX_ENTRIES 2000`、`MAX_FAMILIES 128`（`:22-23`）；loader 2 可带 `families`（`docs/design/architecture-v2.md:152-181`）；远程包方案族**不能**声明 `probeVendorIds` 抢已有品牌（`docs/design/architecture-v2.md:172`） | 设备数据更新走「数据包」而非发版，但只覆盖 HID 协议族；安卓端读不读数据包都无用（无 HID 栈） |
| `engine/diagnostics_projection.py` | 只允许固定 allowlist 或可数报告证明映射到 `ReaderHealth.errorCode`，上限 1024 字 / 健康 48 条（`:1-20, 447+`）；`_snapshot()` 健康列表截到 160 条（`server.py:2227-2233`） | 诊断文本面向反馈与桌面；安卓桥不应转发 `health`/`errors` 原文，只可发「在线/不可用」计数 |
| `engine/hid_guard.py` | Tier 0/1/2 写入防火墙；`PASSIVE_READ_ONLY_PROVIDERS` 20 个；`SYSTEM_NON_HID_PROVIDERS` 7 个（`:52-86`） | 任何新平台路径若绕开 engine 就绕开这层防线——方向 C 的安全风险点 |
| `docs/local-api.md` / `docs/privacy.md` | 本地 API「仅 127.0.0.1、拒绝 Origin、仅当前用户 ACL」；程序「不开启公网监听」（`privacy.md:34`） | 安卓局域网接入必须视为**新产品面**，需更新隐私说明与设置项；不能假装是 local API 的延伸 |
| `docs/design/architecture-v2.md` | 「新型号加数据不加代码」；写操作永不进入 JSON（§11） | 安卓看板只消费已投影的只读数据即可，不涉及写 |

---

## 2. 三条安卓路线对比

### 2.1 同一口径能力矩阵

| 维度 | A. 只读伴侣看板 | B. 桥 + 双向/通知 | C. 安卓独立采集 |
|---|---|---|---|
| 安卓能看到多少设备 | PC 能读到的**全部**（134 读取器/71 族/动态蓝牙/Phone Link，当前机器实际在线数） | 同 A，外加通知 | 仅 BLE GATT/厂商广播/OTG 子集；HID 99.3% 不可得 |
| 是否必须有 Windows PC | **是**（手机只显示 PC 采集结果） | 是 | 否 |
| 协议/硬件上限 | 受 PC 端已有协议上限约束 | 同 A；推送受网络/系统权限限制 | Classic HFP 无公开 API；2.4G 接收器需插手机；BLE 扫描后台受 Doze 限制 |
| 新增工程 | 宿主：新 opt-in TLS 监听 + 配对 + 最小投影（C#）；安卓：Kotlin 单页看板 | 在 A 上再叠加：SSE/长连接保活、前台服务、通知权限、手机电量上行端点/卡片 | 安卓：BLE 扫描/GATT 客户端 + 按厂商协议重写 + OTG HID/串口栈；无 engine 复用 |
| 粗估工作量（1 人） | **6–9 人周**（宿主 2–3 + 安卓 3–4 + 联调/安全 1–2；比 §4 中 Phase 0 + Phase 1 的约 4–5 周更保守，余量留给安全评审、配对/TLS 加固与真机联调缓冲） | **+2–4 人周** | MVP（仅 GATT+AirPods 广播）3–4 人周；每增一个厂商协议 **1–3 人日 + 真机**；永远追不上 PC 端 |
| 长期维护 | 低：唯一契约是宿主快照；engine 与 134 读取器零改动 | 中：推送通道与 Android 版本策略（FGS/权限）持续跟进 | **高**：与 `engine/providers` 双份协议实现，两边各自漂移 |
| 隐私/安全风险 | 中：新增局域网监听面，必须 TLS + 配对 + 最小字段 | 中高：持久连接、通知内容、手机->PC 上行数据 | 低网络风险，但权限面大（蓝牙/定位/后台），且绕开 HID 防火墙 |
| 上游仓库改动 | 宿主 2–3 个新 C# 文件 + 设置项 + 文档；`engine/` 不动 | 同 A + 通知/上行模块 | 大：新平台工程，与现有仓库形态不一致 |
| 结论 | **推荐 Phase 1** | **Phase 2 可选** | **不推荐进主线** |

---

### 2.2 路线 A：安卓只读伴侣看板

**现状能直接拿来用的部分**

- 引擎已经把完整的设备状态（含 `percent/charging/buds/dpi.current/low` 所需字段）交给宿主；宿主的 `BuildSanitizedSnapshot()`（`LocalApiServer.cs:1793`）已生成过一份「给外部只读消费者」的 JSON（schema 1，contractVersion 6）。
- SSE 推送与去重已实现：仅在设备或视觉偏好变化时发新 `snapshot`（`LocalApiServer.cs:252-273`），微事件有独立帧类型（`:276-286`）。
- 已有官方本地消费者范例 `plugins/transparent-skin-widget/src/LocalApiClient.cs:1-80`：读 `api-session.json` → 用 `GetExtendedTcpTable` 校验 PID 归属 → Bearer 连接 + 自动重连。

**若要让手机消费，必须补齐的 6 件事（按现状逐条对照）**

| 缺口 | 现状证据 | 需要的新设计 |
|---|---|---|
| 1. 绑定地址 | 只绑 `IPAddress.Loopback`（`LocalApiServer.cs:203`），文档亦为红线（`docs/local-api.md:12`） | **不要改 `LocalApiServer`**。在宿主新增独立、**默认关闭**的「伴侣网桥」监听器，只绑定用户选定的网卡/端口；界面明确显示「对局域网开放」状态与一键关闭 |
| 2. 会话发现 | 手机读不到 PC 的 `%LocalAppData%\…\api-session.json`；端口与令牌每次启动轮换 | 网桥有独立配对流程：PC 屏显 6 位一次性配对码（有效期 2–3 分钟）或二维码（含 PC 地址 + 配对会话 id）；配对后用 PAKE（如 SPAKE2）或 TLS 1.3 首次信任 + 证书固定，换取**按设备**的长期令牌（PC 存 DPAPI，手机存 Keystore） |
| 3. 鉴权与传输 | 现有面是明文 HTTP（环回）；只接受本地 Bearer | 局域网必须 **TLS 1.3**（自签 + 首次配对固定指纹，或 Noise_KK）；禁止明文回退（Android 9+ 默认也禁 cleartext）；配对失败限速/锁定；令牌可撤销、可列出已配对设备 |
| 4. 浏览器/PWA 不可直连 | `Origin` 头一律 403（`LocalApiServer.cs:614`）；文档明确「不要在网页/OBS 浏览器源中直连接口」（`docs/local-api.md:58`） | 安卓做**原生 App**（Kotlin/OkHttp），不用 WebView/PWA 直接 fetch；若做 PWA，网桥也需专门处理 Origin/CORS——不推荐 |
| 5. 快照最小投影 | 完整快照带 `supporterSession`（含票据）、`audio`、`audioControlAuthorized`、`audioAuthEpoch`、`visualPreferences`、`imageRevision`、`devices[].controls`（`LocalApiServer.cs:1931-1945`；`server.py:1258-1291`） | 网桥**只发白名单字段**：`schema, generatedAtUtc, appVersion, deviceCount, devices[{id,name,kind,percent,charging,fresh,online,connectionState,low,buds?}]`；不要转发 `supporterSession/audio/controls/errors/health/visualPreferences/imageRevision/packControlOps`；`id` 用已有 `device-<24hex>` 假名 |
| 6. 发现与系统权限 | Android 17（API 37）起局域网访问需要 `ACCESS_LOCAL_NETWORK` 运行时权限（`NEARBY_DEVICES` 权限组）；Android 16 及以下默认放行 | 用 `NsdManager`（mDNS `_myfinder._tcp`）发现或手动填 `IP:端口`；目标 SDK ≥ 37 时在清单声明并在首连前请求；权限被拒时给出明确引导 |

**为什么不用「宿主内改一个开关允许 0.0.0.0」**：这会直接违反 `docs/local-api.md:12` 与 `docs/privacy.md:34` 的承诺，也让含 `supporterSession/audio` 的完整快照进入局域网——不可接受。

**引擎侧是否要改**：**不用**。`engine/server.py` 的 stdin/stdout 快照已包含网桥需要的一切；Phase 1 改动全部落在 C# 宿主（新文件，例如 `scripts/src/Overlays/LanCompanionServer.cs` + 设置页）与 Android 工程。唯一需要 engine 配合的是确认 `low` 按当前告警阈值算——该值目前由宿主 `ThemePalette.IsLow` 在快照时计算（`LocalApiServer.cs:1807`），网桥复用同一函数即可。

**安卓端最小界面（MVP）**：设备卡列表（名称/图标、百分比、充电状态、在线/休眠、TWS 左/右/盒），顶部连接状态条 + 上次更新时间，下拉刷新；无写操作、无设置同步、无账号。可选：低电量本地逻辑用快照里的 `low` 字段，不自行算阈值。

---

### 2.3 路线 B：Windows 主机桥接 + 安卓双向/通知

在 A 的已配对 TLS 通道上叠加：

**B1 低电量推送（PC → 手机）**
- 现成能力：`BatteryNotifier.cs:44-53` 已有双级阈值（Warning/Critical 独立锁存 + 5% 滞后）、充满/开始充电/ChargeGuard、按设备静音（`DeviceSettings.cs:940, 977-983`）；`LocalApiServer` 已有 `micro_event` 五类（`LocalApiServer.cs:1828-1836`）。
- 现成通道**不能直接用**：`WebhookNotifier` 仅 `https://`（`:65-77`），且 `IsBlockedIpAddress` 拦截 `10/8`、`172.16/12`、`192.168/16`、`127/8`、CGNAT 等（`:17-42`），明确拒绝 `.local/.internal/home.arpa`（`:79-93`）。它面向 Bark、Server酱、PushPlus、飞书、钉钉、企业微信、Telegram、自定义共 8 模板（`DeviceSettings.cs:149-151`、`WebhookNotifier.cs:145-158`）。
- 设计：局域网内推送走 A 的 TLS 长连接（SSE 或 WebSocket）——手机 App 用前台服务 `connectedDevice` 维持连接（Android 14+ 需声明 `FOREGROUND_SERVICE_CONNECTED_DEVICE`，运行时前提包括已授予 `BLUETOOTH_CONNECT/SCAN/ADVERTISE` 或声明 `CHANGE_NETWORK_STATE`/`CHANGE_WIFI_STATE`/`CHANGE_WIFI_MULTICAST_STATE` 之一）。Android 13+ 通知需运行时 `POST_NOTIFICATIONS`。
- 隐私注意：锁屏通知默认只显示「某设备电量低」，可在 App 内关闭具体百分比；不要把 `supporterSession`/音频信息带进去。

**B2 手机电量回传（手机 → PC）**
- 已有路径：手机装 Microsoft Phone Link 并配对 Windows「手机连接」→ PC 端 `phone_link.py` 读卡片即得（30 分钟过期，`phone_link.py:34, 222`）。这不需要我们写代码，但依赖微软生态且只有中/英/日三种卡片文案。
- 若要自建：安卓 App 在已配对通道上用独立 scope 的令牌定期 `POST /companion/v1/phone-battery {percent, charging, sampledAtUtc}`；PC 网桥写入内存，并让宿主以一张独立的「手机」卡显示（**不要**伪装成 device_pack/engine provider，因为它没有 HID 身份与物理证据链；若坚持进 engine，需要新的 `provider` 源并重新审查脱敏与展示规则——上游影响大，不推荐 Phase 2 做）。
- 注意：`server.py` 的公开设备模型按 `physical_id` 做脱敏和合并（`server.py:2182-2215`），手机卡没有物理路径，应留在宿主展示层。

**B 的 go/no-go**：只有在 A 有真实留存（愿意每天打开/常驻）且有人明确要求推送时才推进 B；否则长期多一个前台服务和权限面，收益不确定。

---

### 2.4 路线 C：安卓端独立采集（诚实的技术评估）

1. **USB / 2.4G HID 接收器（占 99.3% 静态设备）**
   - 协议前提是 Windows `hidapi` 的 feature/output report 与 `HidP_GetCaps` 证明的精确报告长度（`engine/topology.py:526-608`、`engine/battery_hid.py:210-353`）；方案族 JSON 里写的是 report ID + 字节位置（`docs/design/architecture-v2.md:43-55`）。
   - Android 有 USB Host API（`UsbManager` + `UsbDeviceConnection`），但：需要设备声明 `android.hardware.usb.host`、每次插入弹权限对话框、要自己实现 HID 报告描述符解析与中断/控制传输；**而且接收器必须物理插在手机上**，不能同时插在 PC 上——这等于让手机冒充 PC，追踪的是手机旁那一只设备，不是 PC 的外设。
   - 蓝牙鼠标/键盘走 BLE HID 的，安卓系统自己接管输入，第三方 App 去连 GATT 往往被系统抢占或无法同时连接。
2. **经典蓝牙 HFP/HSP 电量**
   - PC 端的做法是读 Windows 系统属性 `DEVPKEY_Bluetooth_Battery`（`bluetooth.py:1-15`），它由 Windows 蓝牙栈根据 HFP 电池指示写入。
   - Android 公开 SDK **没有**第三方可用的接口读已配对经典设备的电量。AOSP 的 `BluetoothDevice.getBatteryLevel()` 在源码里是 `@SystemApi`、`@RequiresPermission(BLUETOOTH_PRIVILEGED)` 并标注 `@hide`（AOSP android-34 `BluetoothDevice.java`；提交 `8bc5573` 明确其为受限系统 API）。Settings 里能看到是系统特权应用的待遇。
   - 结论：Classic 耳机/手柄电量在 Android 上**基本不可做**（除非用户授予系统级权限或 root，不在产品考虑范围）。
3. **BLE GATT Battery Service `0x180F` / Battery Level `0x2A19`**
   - 可行：`BluetoothGatt` 连接 + `readCharacteristic`（或订阅通知）。前提是设备本身暴露 GATT Battery Service；很多 BLE 鼠标/键盘/手环有，但大量 2.4G 耳机和私有协议设备没有。
   - 权限：target Android 12+（API 31+）必须声明并运行时申请 `BLUETOOTH_SCAN`、`BLUETOOTH_CONNECT`（`BLUETOOTH_ADVERTISE` 仅广播时需要）；不推导位置时对 `BLUETOOTH_SCAN` 加 `android:usesPermissionFlags="neverForLocation"`，并把 `ACCESS_FINE_LOCATION` 设为 `maxSdkVersion="30"`；target Android 11 及以下则必须 `ACCESS_FINE_LOCATION` 才能扫描。注意 `neverForLocation` 会导致部分 BLE beacon/广播被系统过滤掉。
   - 覆盖：本仓库只用它做 Windows 侧兜底（`MyFinderBtBridge.cs:216-235`），没有对应的「GATT 直读」读取器；安卓若做要从零建协议表。
4. **厂商私有 BLE 广播（AirPods / Black Shark 等）**
   - 本仓库已有成功先例：Apple Continuity `0x004C` TLV `0x07`（`airpods_ble.py:1-20`）、Black Shark `0x05D6`（`blackshark_joybuds_ble.py:1-20`）。Android `BluetoothLeScanner` + `ScanFilter`（按 manufacturer ID）能收同样的广播，不需要配对。
   - 代价：每个厂商一套解析与真机验证；扫描必须持有 `BLUETOOTH_SCAN`；后台/息屏时系统会节流或停止扫描，需要前台服务；Doze 下不可靠；还要处理「设备正连着别的主机时不广播」的情况。
5. **后台与权限现实**
   - Android 14+（API 34）每个前台服务必须声明类型并申请对应权限；蓝牙/USB 持续连接场景对应 `connectedDevice`（`FOREGROUND_SERVICE_CONNECTED_DEVICE`），运行时前提是已获 `BLUETOOTH_CONNECT`/`ADVERTISE`/`SCAN` 之一，或清单声明 `CHANGE_NETWORK_STATE`/`CHANGE_WIFI_STATE`/`CHANGE_WIFI_MULTICAST_STATE`/`NFC`/`TRANSMIT_IR` 之一，或已 `UsbManager.requestPermission()`。
   - Android 13+ 需要运行时 `POST_NOTIFICATIONS` 才能展示常驻通知。
   - Android 17（API 37）起访问局域网需 `ACCESS_LOCAL_NETWORK`（即便方案 C 不用网络，若 App 带任何局域网/发现功能就会触发）。
   - Android 9（API 28）起默认禁止明文 HTTP；任何手机<->PC 通信都必须 TLS。

**C 的定位**：如果社区里有人只想在手机上被动看一眼 **AirPods 三电量**，那可以做成一个独立的、只支持厂商 BLE 广播的小 App（相当于把 `airpods_ble.py` 的解析用 Kotlin 重写）；但这和「MyFinder 安卓版」不是同一个产品，也不应污染主仓库的 134 读取器体系。

---

## 3. 安全、隐私与分发

### 3.1 网络暴露与鉴权

| 风险 | 要求 |
|---|---|
| 监听面 | 新监听器**默认关闭**；开启时仅绑定用户选择的私有/本地接口，禁止 `0.0.0.0`/`::` 通配；界面常显开放状态；可随时关闭并立即吊销会话 |
| 传输 | 必须 TLS 1.3；不提供明文 HTTP 回退；首次配对用一次性码 + 密钥交换，配对后证书指纹固定（自签即可，不依赖公网 CA） |
| 配对 | 6 位一次性 PIN/二维码，2–3 分钟过期，失败 N 次锁定；PC 端逐设备显示已配对列表（名称、最后连接时间），支持单独撤销与全部撤销 |
| 令牌 | 每台手机独立令牌（非共享）；PC 用 DPAPI 保存，手机用 Android Keystore；可旋转；不在 URL/日志/通知中回显 |
| 重放/中间人 | 每次会话短时有效 token + TLS 通道绑定；SSE 断线重连需重新校验；配对码一次性 |
| 拒绝服务 | 并发连接上限（参考现有 8 连接/4 SSE，`LocalApiServer.cs:51-54`）；请求体大小上限；按 IP/会话限速；慢读超时 |
| 现有本地面 | **保持** `LocalApiServer` 完全不对外；不新增其绑定地址参数；`api-session.json` 不离开本机 |

### 3.2 最小数据面（安卓网桥白名单）

从宿主快照只取：`generatedAtUtc`、`appVersion`、`devices[]` 中的 `id`（`device-<24hex>`）、`name`、`kind`、`percent`、`charging`、`fresh`、`online`、`connectionState`、`approximate`、`low`、`buds`（左/右/盒 + 充电 + 在盒）。  
**明确排除**：`supporterSession`（票据/会员号）、`audio` 列表、`audioControlAuthorized/audioAuthEpoch`、`visualPreferences`、`imageRevision`、`devices[].controls`、`packControlOps`、`errors`、`health` 原文、任何本机路径或图片路径（`/api/v1/device-image-path` 的返回值也不得转发）。  
理由：现有引擎层已做脱敏——名称中混入的序列号/路径用 `_secret_redaction` 替换为 `[redacted]`（`server.py:395-416, 781-790`），`id` 为不可逆假名（`server.py:387-388`），诊断输出走 allowlist（`diagnostics_projection.py:1-20`）——网桥不要再把引擎避开的字段新暴露出去。

### 3.3 Android 权限清单（建议）

| 权限 | 何时需要 | 说明 |
|---|---|---|
| `INTERNET` | 方案 A/B | 基础网络 |
| `ACCESS_NETWORK_STATE` | A/B（可选） | 判断 Wi-Fi 可用性 |
| `ACCESS_LOCAL_NETWORK` | A/B，target API 37+（Android 17） | 运行时权限，属 `NEARBY_DEVICES` 权限组；Android 16 默认开放，Android 17 起强制 |
| `POST_NOTIFICATIONS` | B（及任何常驻通知） | Android 13+ 运行时申请 |
| `FOREGROUND_SERVICE` + `FOREGROUND_SERVICE_CONNECTED_DEVICE` | B 长连接/推送常驻 | Android 14+ 必须声明类型；运行时前提见 §2.4-5 |
| `BLUETOOTH_SCAN` | 仅 C | 建议加 `neverForLocation`；会过滤部分 beacon |
| `BLUETOOTH_CONNECT` | 仅 C（GATT/已配对设备） | Android 12+ 运行时权限 |
| `ACCESS_FINE_LOCATION`（`maxSdkVersion="30"`） | 仅 C，旧系统扫描 | Android 11 及以下必须 |
| `android.hardware.usb.host`（feature） | 仅 C 的 OTG 部分 | `required="false"` 并运行时检查 |
| 明文流量 | A/B/C 一律禁止 | `usesCleartextTraffic=false`（Android 9+ 默认） |

### 3.4 分发与合规

- 仓库许可是 **AGPL-3.0**（`LICENSE`、`docs/collaborator-handoff.md:3`）；Android App 作为独立客户端，是否/如何触发 AGPL 义务需维护者决定，不在本评估范围（非法律意见）。
- 分发渠道：APK 旁装 / GitHub Releases 对现有 Windows 用户最一致；上架 Google Play 需填「数据安全」表（局域网访问、附近设备权限、通知），并补个隐私说明（不上传云端、无账号）。
- 不在安卓端复刻的功能：设备图片、皮肤插件、DPI/控制、支持者票据、音频控制。
- 文档需同步：新增 `docs/android-companion.md`（协议、配对、权限），并修正 `docs/privacy.md:34` 的「不开启公网监听」表述（应改为「可选、默认关闭、仅用户主动开启的配对局域网通道，TLS 加密」）。

---

## 4. 推荐分阶段路线图（MVP）

### Phase 0 — 可行性与需求验证（约 1 周，不写产品代码）

- 原型（仅本地脚本）：读 `api-session.json` → `getSnapshot` → 裁剪白名单字段 → 在 PC 本机以 TLS + 配对码暴露给小局域网 → 安卓真机（Android 12/14/17 各一台）显示设备卡。
- 验证点：TLS 配对流程可用；SSE 断线重连 < 5 s 恢复；中文设备名/图标正常；功耗可接受。
- **Go/No-Go**：
  - Go：维护者认可「只读伴侣」定位；至少 3 位真实用户（含 hhh 侧）愿意长期使用；原型在 3 台手机上无崩溃。
  - No-Go：若用户真实需求是「不带 PC 看外设」，则直接说明不可行（由 §1.3 的 99.3% HID 决定），不要转去做 C。

### Phase 1 — 只读伴侣 MVP（约 3–4 周）

**上游影响（最小面）**：`engine/` 不动；`LocalApiServer.cs` 不改（仅在需要时复用其 `EscapeJson`/快照字段）；新增 2–3 个 C# 文件 + `DeviceSettings` 新字段（`Order` 最大当前 98，`DeviceSettings.cs` 内 `Order=98`，新字段按既有约定递增）+ `lang/*.lang` 双语键 + 文档。测试：新增 C# 单元测试（配对/令牌/最小投影/拒绝 Origin 与明文）与现有 `tests/Run.ps1` 套件。

**交付物**
1. 宿主「伴侣网桥」：默认关，仅用户选定网卡，TLS 1.3，一次性配对码 + 证书固定，按设备令牌，可撤销；只发最小投影（§3.2）；SSE 推送；连接数/速率限制；不写任何 engine 文件。
2. Android App（Kotlin，单 Activity）：配对（扫码/输码）、设备卡列表（含 TWS 三电量）、连接状态与最后更新时间、下拉刷新；无写操作、无设置同步。
3. 文档：`docs/android-companion.md`、设置页说明、`docs/privacy.md` 更新。

**验收标准**：配对 ≤ 30 s；快照到界面延迟 ≤ 2 s；连续 24 h 无崩溃/无内存增长异常；网桥关闭后端口不可达；错误令牌/明文请求被拒；抓包确认无 `supporterSession`/路径/票据字段。

### Phase 2 — 双向与通知（约 +2–4 周，可选）

- 低电量/充满/开始充电推送：复用宿主 `BatteryNotifier` 事件经已配对 TLS 流下发；安卓前台服务（`connectedDevice`）+ `POST_NOTIFICATIONS`；锁屏文案可关百分比。
- 手机电量回传（可选）：独立 scope 令牌上行 → 宿主展示一张手机卡；**不**进 engine、不伪装为 HID 设备。
- **Go/No-Go**：Phase 1 发布后 4 周内有 ≥ 3 位用户持续使用且 ≥ 2 位明确要求推送；安卓端崩溃率与耗电在可接受范围。

### 明确非目标（Non-goals）

- 不在 Android 重写/移植 134 个读取器、71 个方案族或任何 HID 协议。
- 不把 `LocalApiServer` 绑定到非环回地址；不把 `api-session.json` 或令牌交给任何外部进程/手机。
- 不开放任何写操作（DPI 切换、控制、音频）。
- 不引入云账号/云中转（现有 Webhook 面向公网服务，另议；不用于局域网）。
- Phase 1 不改 `engine/` 任何文件，不改数据包/方案族格式。
- 不在安卓端展示支持者票据、设备图片、音频状态。

---

## 5. 附录：阅读时发现的 `engine/` 架构优化观察（只记录，不改代码）

> 与第三批「热路径性能」补丁（`families` 选择/去重）和第一批「bluetooth 健壮性」补丁不重叠。

| # | 观察 | 位置 | 影响 / 可选方向 |
|---|---|---|---|
| A1 | `docs/local-api.md` 落后于实现：未记录 `contractVersion: 6`、`capabilities`、`safeTopInsetPx`、`supporterSession`、`audio`/`audioAuthEpoch`、`visualPreferences` 新键、设备 `imageRevision`、`snapshotSeq`，也未提 `/api/v1/audio-action`、`/api/v1/device-image-path`、`/api/v1/verify-ticket`；示例设备 id 仍为 `mouse:atk-f1`，实际为 `device-<24hex>` | `docs/local-api.md:91-121` 对 `LocalApiServer.cs:48-50, 743-752, 1931-1945`；`server.py:387-388` | 文档与安全说明失配；第三方按文档接入会误判「严格只读」。建议单独 PR 更新文档（不涉及行为） |
| A2 | 文档中的计数漂移：`docs/architecture-and-workflow.md:28` 写「134 读取器 · 64 声明式方案族」（实际 71）；`docs/collaborator-handoff.md:27, 35, 98` 写 132 / 124 读取器、49 方案族、1,075 静态索引（实际 134 / 71 / 1308）；`README.md:45` 为正确数字 | 见左；实测 `compatibility.json`、`known_ids.py --json` | 交接文档过期。可改为由 `catalog.py`/测试生成或校验 |
| A3 | `server.py` 单文件 3818 行：`BatteryEngine` 类占 `:1888-3625`（约 1737 行），`main()` 在 `:3681-3815` 里内联 JSON 命令解析、校验与分发 | `engine/server.py:1-7, 1888, 3681-3815` | 可读性与评审成本高；可把「IPC 命令路由」拆成独立模块（需保持 stdin 行语义与 `family_memory` 回复顺序，风险中等） |
| A4 | `_monotonic_now()` 在 `bluetooth.py:1019` 与 `hidlist.py:49` 重复定义（实现相同） | 两处 | 可抽到公共小工具；纯整理 |
| A5 | `bluetooth.py:merge()` 在循环内做函数级 `from dataclasses import replace`（`:962, 971`） | `engine/providers/bluetooth.py:962, 971` | 极小开销，可提到模块顶部；与第一批补丁同一文件，注意合并冲突 |
| A6 | 蓝牙保留约 220 行内嵌 PowerShell 脚本（`PS_WINRT_COMMON` 等，`:253-473`）作为原生桥兜底，同时还有 C# `MyFinderBtBridge.cs` 355 行实现同一 WinRT/GATT 语义 | `bluetooth.py:253-473`；`scripts/bt-bridge/MyFinderBtBridge.cs:1-355` | 双份维护；原生桥稳定后可考虑把 PowerShell 降级为仅诊断/开发用途（需评估旧包兼容） |
| A7 | 两家「原生」读取器在 C# 宿主内实现（ATK A9 Air+ `373B:1278`、HyperX Cloud Alpha Wireless `03F0:098D`），并列入 `server.py:NATIVE` 从 engine 侧排除；它们不走 `hid_guard` 的 Python 防火墙 | `scripts/src/Devices/HidBattery.cs:85-280`、`HeadsetBattery.cs:27-231`；`server.py:268`；`compatibility.json:nativeProfiles` | 架构不对称：2 型号的协议与安全约束在 engine 之外；任何新平台（含安卓）都要额外重写；可记录为技术债 |
| A8 | `_snapshot()` 在 `complete` 时附带整份 `familyMemory`（最多 256 设备；`STDIN_LINE_LIMIT` 注释估计约 40 KiB） | `server.py:945, 2242-2248`；`docs/design/architecture-v2.md:73-82` | 宿主必须持久化并回传；若未来快照用于移动端/日志，应剔除该内部字段（网桥白名单已排除） |
| A9 | 读取子进程槽固定为 2（`self.children = [ReaderProcess(), ReaderProcess()]`），单个槽卡住要靠超时 kill 才释放 | `server.py:1950`；`isolation.py:1-7` | 慢蓝牙（14 s 预算，`server.py:3018`）与 USB 查询共享 2 槽，极端情况下排队；为设计取舍，记录备查 |
| A10 | `PROVIDER_VIDS` 共 128 项，刻意缺少 5 个系统/动态 provider（`bluetooth`、`xinput`、`airpods_ble`、`phone_link`、`families`）；`families` 在导入时由 JSON 计算后追加 | `server.py:164-267` | 现状正确，但缺显式校验测试；新增 provider 忘写 VID 会静默变成「无 VID 预筛」并在每轮全量轮询。可考虑加断言 |
| A11 | `/api/v1/device-image-path` 会向持有会话令牌的本机进程返回用户卡片图片的**绝对路径**；`/api/v1/audio-action` 是**写操作**（独立 audioToken） | `LocalApiServer.cs:48-50, 715-718, 743-752` | 与 `docs/local-api.md:48-51`「严格只读、永不暴露路径」的表述不一致；令牌在同机泄漏时影响面更大。记录备查（安卓网桥不得复用） |
| A12 | 引擎公开设备模型里 `controls` 会进入 `normalise()` 输出（含 `dpi.canSet` 等能力位，`server.py:1258-1291`），而宿主再据 `normalise_controls` 公开投影 | `server.py:1249-1291`；`GenericBattery.cs:239` | 安卓/第三方消费时容易误把能力位当成可调用接口；网桥白名单已整体排除 `controls` |

---

### 附：核对过的关键数字与出处

- `PROVIDERS` 133 项：`engine/server.py:47-161`；`+ standard_hid`：`server.py:1412-1414, 1895`；`compatibility.json` 的 `readers` 134 条。
- 方案族 71 个、331 型号行、output 51 / feature 15 / listen 11（仅 listen 5）、整品牌试读 20、`standAsideFor` 58：`engine/families/builtin/*.json` 遍历统计。
- 静态索引 1308 设备 / 135 VID / 未解析 4 / 部分 2：`python3 -I engine/known_ids.py --json`。
- 按类别：HID 报告 I/O 123 个读取器、对应 1299/1308 条索引（99.3%）；USB CDC 3；内核 IOCTL 2；系统蓝牙 1；XInput 1；WinRT 广播 1；Phone Link 1；HID 枚举+BLE 广播 1。
- Android 权限与限制：`developer.android.com/develop/connectivity/bluetooth/bt-permissions`（2026-12-24 更新）、`developer.android.com/develop/background-work/services/fgs/service-types`（`connectedDevice`）、`developer.android.com/privacy-and-security/local-network-permission`（2026-12-04 更新，Android 17/API 37 起 `ACCESS_LOCAL_NETWORK`）、AOSP `BluetoothDevice.getBatteryLevel()`（`@SystemApi` / `@hide`）与提交 `8bc5573`。
