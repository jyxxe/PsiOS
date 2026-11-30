# 实现与验证进度

截至 2026-11-28，PsiOS 单节点 Core 提供独立的 Linux amd64 静态二进制，以及供 Ubuntu 24.04 宿主使用的可选 .deb 包。Alpine 用户空间用于验证 Core 独立运行。Ubuntu Minimal QEMU 开发环境用于验证 systemd 和虚拟机引导。独立的 UEFI 开发盘可直接从 GPT 启动，断网使用本机账户与 CLI，将节点状态保存在 ext4，并用第三分区持久保存用户主目录。可用构建回执核对运行清单与 EFI 制品，启动时先检查 Core 及引导脚本摘要。CLI 和本机 Agent 都通过同一权威执行任务。PsiOS 原生镜像基底仍由 ADR-01 跟踪，Helium、Neon、Argon 的 EditionReady 验收尚待完成。[独立运行](core-local.md#portable-amd64-core) · [基底决策](v1/adr/ADR-001.md) · [启动验收](../tests/qemu_boot.py) · [独立开发盘](native-disk.md)

| 领域 | 已实现并验证的范围 | 部分支持、待开发或待取得的证据 |
| --- | --- | --- |
| 安装、升级与发布 | Ubuntu 24.04 amd64 上用 apt 从实际旧包升级，验证启停、清除、重装、配置和节点数据保留。Ubuntu Minimal 已验证 SeaBIOS 与 OVMF 引导。原生 UEFI 盘支持停机升级、数据保留和原盘独立启动。 支持已登记证书的签名统一内核镜像。OVMF 可拒绝改动的 initrd，签名离线升级要求原证书。 独立 UEFI 救援光盘可用已登记证书签名并导出，已验证启用 Secure Boot 时可只读核验真实卷，停用固件验签或附着可写盘时拒绝检查。新盘可独立设置状态和主目录容量。真实 OVMF 验收覆盖较大主目录写入、断电日志重放及升级时保持原 GPT 分区布局。首次安装可从准备或部分发布阶段的断电恢复，已验证保留部分发布节点的身份和凭据。支持额外 virtio 数据盘，拒绝重复或分散的部署分区。启动失败时关闭已挂载的持久分区。单节点 Task 核对整盘代次、几何和分区依赖。已用真实 loop 替换、调整大小和 Device Mapper 验证旧布局证据失效。原生盘的独立临时空间已在 UEFI 来宾验证普通账户写入、容量和 inode 耗尽，以及断电和正常重启后的清理。 | 开发包按源码版本排序。CI 暂存制品 14 天，独立归档与可选 .deb 有主线源码构建证明。正式签名渠道、物理安装、自动引导切换和回退、证书轮换及真实硬件验收待开发。[包验收](../tests/debian-install.sh) · [启动验收](../tests/native_disk.py) · [首次断电](../tests/native_enrollment.py) · [双盘验收](../tests/native_storage.py) · [原生盘升级](../tests/native_upgrade.py) |
| 宿主与网络 | 查询真实 procfs、sysfs 和本机网络命名空间。接口、路由表、策略路由规则及实际选路分别授权。Linux RTNETLINK 可读取接口、地址与对端、IPv4/IPv6 路由、独立表及下一跳，已在无 iproute2 的命名空间验收。路由或规则变动使各自的分页失效，已结算制品可在重启后读取。策略路由规则保留同优先级的内核匹配顺序，格式 7 到 8 实测保留原路由游标和授权。IPv4/IPv6 实际选路可按 UID、mark 或端口查询出口和下一跳，保留内核拒绝原因。 已登记端点可经授权观察真实 IPv4/IPv6 TCP 连通性，并核对指定解析器的 DNS 回复。探测保留独立结果，旧授权不会随端点变更转移。原生开发盘可启用单个按 MAC 选定的 virtio 网口，按 DHCP 租约配置 IPv4 地址、DNS 及选项 121 路由。真实 OVMF 和隔离 TAP 验收覆盖路由优先级、续租替换、客户端强杀后恢复、部分失败清理及普通默认网关回退。原生盘可按 MAC 配置静态 IPv4、静态 IPv6 或双栈。真实 OVMF 验收覆盖链路本地 IPv6 网关、重复地址检测、两族回滚、保存的配置核验与离线升级。真实 systemd 单元可在配置的允许范围内查询、启停及核实未知结果。 | 管理连接认证确认和在线配置回退、DHCPv6、SLAAC、权威 DNS 配置资源、驱动与固件生命周期待开发。[宿主管理](core-runtime.md) · [网络测试](../tests/test_network.py) · [端点探测测试](../tests/test_network_probe.py) · [格式 5 升级](../tests/network_routes_upgrade.py) · [格式 7 升级](../tests/network_rules_upgrade.py) · [格式 9 升级](../tests/route_lookup_upgrade.py) · [有线接入验收](../tests/native_dhcp.py) · [静态 IPv4 验收](../tests/native_static_ipv4.py) · [静态 IPv6 和双栈验收](../tests/native_static_ipv6.py) · [服务测试](../tests/services.py) |
| Core、身份与恢复 | 本机 Unix socket 核验主体与 UID。资源版本、审批、授权预算、Task、Operation 和事件共享 SQLite 权威。新签发的授权在同一内核启动中执行 UTC 和经过时间双重期限，已验证真实回拨、守护进程重启、时间命名空间变更和原格式升级。 新 Task、审批和执行许可也遵守同一时限。独立来宾回拨 UTC 后，过期写入未执行，重试沿用原截止点。备份发布检查点拒绝过期许可。调度器支持并发、暂停新领取、取消及幂等重试。`Task.Wait` 可等待原任务结算或修订变化，已验证撤权、断连、限额和旧守护进程兼容。一次性、有限次 UTC 固定间隔及每日 IANA 时区调度以稳定触发 ID 提交普通 Task。日历固定夏令时策略和 UTC 窗口。 当内核启动不变时，经过时间约束定时触发窗口。真实回拨验收覆盖一次性、固定间隔与日历调度，重启守护进程后仍保留原结算和预算。已验证进程崩溃后的有界补跑、重叠审批、撤权、队列压力和原触发 ID 的跨版本保留。Core 观测 state 与 witness 的磁盘余量，可按部署阈值暂停新任务和模型租约。独立授权的资源压力 Task 记录 Linux PSI、OOM 及守护进程 cgroup 的实际用量和配置值，已验证真实 CPU、内存与 PID 限额及缺少内核信号时的诊断。原生盘可直接对 Core 强制限额并在组 OOM 后恢复，停机升级沿用原限额。停服核验可在私有副本检查 WAL、外键、见证和所有者凭据。宿主故障时，独立救援内核可通过只读 raw ext4 或 GPT 分区核验状态，并在限额副本重放 ext4 日志。已验证 SeaBIOS 与 OVMF 救援光盘。 | 权威在单机。更复杂的日历规则、带生效边界的修订、合并补跑、盘外信任锚、逐任务物理容量预留、历史资源保留与长期回收待开发。[余量测试](../tests/test_platform.py) · [系统测试](../tests/system.py) · [一次性调度](../tests/test_schedule.py) · [外部救援](offline-rescue.md) · [故障恢复](../tests/test_offline.py) |
| 应用与存储 | Docker OCI 按本机镜像摘要安装、限额运行、停止、切换或选回 Release。单卷离线备份可原地验真和恢复。保留可信清单摘要时，独立工具可在配置、数据库及见证离线时核验复制出的备份，按原模式和时间恢复到新目录。`Backup.Export` 支持经逐块授权与审计的 SDK 和 CLI 导出，完整核验后发布可独立恢复的副本。已验证篡改、空间不足及并发发布。恢复前检查目标数据块和 inode，发布前复核权威存储余量，激活前按摘要检查新卷的实际内容及元数据。卷和备份拒绝覆盖已有发布路径，失败或重启可回收暂存树。本机备份可用持久发布证据核实丢失回执，经原任务登记。已验证复制中断后释放未发布操作的占用，发布后强杀时保留占用，拒绝损坏和替换目录，并从核实的原备份还原数据。 本地卷可按整个数据目录或子树查询逻辑字节、实际分配块和 inode 项数，扫描与托管写入互斥。 状态盘和见证盘支持独立的空闲 inode 阈值。同一设备上的受管卷分配采用两者较高的阈值。真实 32 MiB、512 inode 的 tmpfs 验收覆盖批准后空间不足、原子替换保留旧内容、已入队读删继续执行，以及释放空间后的重新准入。 节点挂载拓扑可核对主次设备号、bind 来源的文件系统根、只读范围和传播组。已核实启动检查点的运行中容器可结算丢失的 Task 回执。实际 Docker 验收覆盖无卷启动、获准目录绑定、配置漂移和 cgroup v2 限额观测。实际限额超过批准值时会拒发启动恢复凭据，旧凭据可刷新。 系统 Flatpak 的默认安装支持分批读取应用引用、来源和完整提交。另一项 Node 授权可按固定提交查询实际静态权限。Shell HTTP 验收覆盖分页和撤权。Chromium 验证实际权限展示、最小化清理及撤权后拒绝。两版 MCP STDIO 可读取清单，现代协议可在 Core 重启后恢复原句柄。[真实部署、MCP 与恢复](../tests/test_flatpak_inventory.py) · [浏览器验收](../tests/test_shell.py) | 缺少发布检查点、最终备份不可达、恢复卷创建结果不明或容器退出后丢失启动回执等场景仍需核实。应用内一致性、物理容量预留、跨机备份、在线多卷一致性、Flatpak 在原生镜像中的供应与应用生命周期、动态 Portal 接入、第三方商店与可选 Dataset、Knowledge、TableFS 待开发。[容量与备份验收](../tests/test_backup.py) · [暂存回收与激活](../tests/test_storage_recovery.py) · [OCI 真机引擎测试](../tests/oci.py) · [丢回执测试](../tests/oci_recovery.py) |
| Agent 与协作 | 本机提供独立 Agent 和 Provider 身份、版本化 Skill、绑定 Linux 启动身份与挂起计时的模型租约、持久多轮 Session、受权工具派发与取消。已通过 SmolLM2 在禁网 CPU 环境派发真实盘点 Task。已验证 Provider 报告的输入和输出 Token 随决策结算到原调用记录，支持崩溃重放。Provider 可用私有暂存目录，在工作进程丢失响应后交付原决策。显式入队的 Session 可由独立 Provider 按 Model 持续领取。现有定时触发可借助明确授权的 Task 原子创建会话并保留起源。已验证领取竞争、撤权、租约过期和响应中断后的事务恢复。定向信号支持幂等发送、等待、重投、条件确认和一次性触发会话。 本机 PsiFlow 支持不可变的字面量 Task 依赖图、基于固定任务制品的条件选择和已选分支汇合。 支持将前驱的制品字符串固化为普通 Task 输入，已验证重启保留审批内容、越权和超长拒绝，以及原生盘断电后保留输入引用。分支与前驱回执可随进程重启和断电恢复。 新 WorkflowRun 的步骤继承原经过时间窗口。原生来宾真实回拨和同次启动重启后，过期实例保留未执行回执且未占用预算。已验证审批后重启、取消、撤权、队列压力及实际写入丢回执时阻塞后继并经对账恢复。本机私聊支持邀请、成员授权、持久文本、去重和已读位点。已验证丢发送回执、进程故障、撤权、跨会话游标与容量压力。本机多人房间使用同一消息账本，支持邀请、加入后历史、移除、退出、所有权交接和有效期内恢复归档，已验证成员撤销与发送竞争、重新加入及现有私聊原地升级。 | 按外部认证事件触发会话、云模型适配与计费、完整 Service Bus、群聊线程、订阅投递与跨协议桥接、编排补偿与 Computer Use 待开发。[运行协议](core-runtime.md) · [Provider 队列验收](../tests/test_model_queue.py) · [多主体测试](../tests/test_runtime.py) |
| 本机 Project | 私有成员角色和项目级授权同时生效。工作项可指定责任人和有向依赖，并凭固定 Task 结果交由独立主体验收。评审期间保留原制品，单独的关闭操作接受交付并解锁依赖。项目可按当前成员角色和授权分页查询。管理者可重新指派就绪项，或在保留历史和解除制品保留的同时终止在途工作。Milestone 组织固定工作项，关闭时记录已接受的工作项精确版本。原生 Agent 可提交固定 Task 制品。工作项也可绑定工作流中固定步骤的原 Task 产物，历史查询继续逐次校验项目与结果权限。CLI 和 Rust SDK 使用同一 System API。 | 当前支持单个 Task 或 Workflow 步骤条件。可变里程碑计划、复合条件、跨节点 Project 与外部 Issue/CI 同步待开发。[本机接口](core-runtime.md#本机-project-与工作项验收) · [多主体及重启验收](../tests/test_project_work_items.py) |
| 用户交互与集群 | 本机 CLI、Rust SDK 和无需模型的传统系统管理入口可用。CLI 与 SDK 可按固定版本分块导出任务制品并核对完整摘要，已验证超过单帧上限的结果。两台从同一未初始化工厂镜像启动的 OVMF 来宾各自生成机器身份、Node ID 和显式登记的 Ed25519 密钥。已验证本机 CLI 交换签名挑战、错误节点拒签、完整重启后读取原确认回执，以及未消费挑战在原期限内因重启失效。[原生签名验收](../tests/native_node_join.py)。本机一次性配对后进入 Shell 桌面，可从 Dock 并排打开节点管理和任务中心。各窗口可单独刷新、最小化、最大化和关闭，恢复时重新读取获准内容。配对期间可创建命名工作区、移动窗口及从概览恢复最小化窗口。宽屏窗口可通过指针或键盘移动、缩放及贴靠。自定义位置和大小在本次配对内保留，关闭窗口或登出后清除。布局可导出并在同一 Core 主体和节点的后续配对中导入，窗口按当前授权读取内容。可核对任务制品的固定版本及完整摘要，预览 64 KiB 内的 JSON，或下载不超过 8 MiB 的原始制品。 | 同一应用多实例、自定义 Dock、自动布局恢复和跨设备同步待开发。[Shell 设计](v1/docs/07-applications-packages-gui.md#5-psios-shell浏览器桌面工作环境)。Shell 远程接入及管理操作、Argon KDE 与 GUI Bridge、节点加入和退出、跨节点路由、租约共识及故障接管待开发。[本机 Shell](core-local.md#本机-psios-shell) · [集群规范](v1/docs/12-cluster-coordination.md) |

配对的桌面会在本机 CLI 会话结束时清除全部窗口中的数据。本机连接使用单个经过认证的等待请求，沿用服务器的空闲与绝对期限。真实浏览器验收覆盖正常退出及进程被强制终止。[会话生命周期测试](../tests/test_shell.py)

Shell 的应用启动器支持名称和英文标识筛选、键盘打开、恢复单实例窗口，以及当前会话的最近使用排序。真实 Chromium 验收覆盖窄屏、Esc 焦点恢复，以及 CLI 退出时清除打开的启动器和搜索词。[启动器验收](../tests/test_shell.py)

“应用管理”按 Core 授权分页展示本机 OCI 应用与版本状态。应用列表和版本历史各自使用 Core 的快照游标。浏览器收到的目录字段限于名称、状态和固定引用。[Shell 目录](core-local.md#本机-psios-shell)

Agent Chat 窗口使用当前主体读取私聊及群组历史。浏览器验收覆盖多页、加入前消息边界、正文作为纯文本、成员被移除后清理、保留原已读位点。显式启用发送后，已用真实 Core 和 Chromium 验证授权撤销、UTF-8 字节上限、回执丢失后的单次落盘和同请求重试。[本机 Shell](core-local.md#本机-psios-shell)

## 原生升级与首次启动

- 原生盘的普通账户可以分配私有伪终端。已在独立 UEFI 来宾核对从设备权限、双向数据、窗口尺寸传递、64 对的挂载上限和关闭后的名额回收。[内核接口验收](../tests/native_pty.c) · [来宾启动与关闭](../tests/native_combined_core.py)
- 原生应用可通过独立的 `/dev/shm` 交换 POSIX 命名共享内存。真实来宾验收覆盖权限、解除命名后的映射、字节与 inode 耗尽、名额回收及重启清理。[跨进程验收](../tests/native_shm.c) · [启动与关机](../tests/native_disk.py)
- 原生生产启动为套接字和网络临时文件单独挂载 `/run`。字节及 inode 上限在真实来宾验证，inode 耗尽时仍可通过原有 Core 套接字提交和完成 Task。硬断电和正常关机都会丢弃运行态文件，下一次启动重新建立套接字。[原生盘验收](../tests/native_disk.py)
- 核实状态卷后发生的早期启动故障会保留最后一条 root 专用记录。实际 OVMF 来宾拒绝全零 machine ID，停机后可只读取得失败阶段及启动 ID。修复后仍能读取原失败记录，Core 权威保持一致。[启动故障记录](native-disk.md) · [停机读取与修复验收](../tests/native_disk.py)

受管 OVMF 首次启动计划支持中断续作。准备记录持久化前，匿名暂存文件随进程退出释放。已有私有副本可在核对原盘身份、内容摘要和同一计划后继续发布。旧版留下的无记录材料仍需人工处置。[操作说明](native-disk.md#核验受管候选盘的首次正式引导) · [首次引导验收](../tests/native_activation.py)

## 本机卷备份与恢复

卷目录分页可固定目录修订。已验证在游标之前插入名字、相同路径换成另一目录时拒绝续页，守护进程重启后可继续读取原目录。格式 147 的既有 MCP 句柄升级后返回原 Task 和原目录页。[卷目录](../tests/test_volume_file_page.py) · [MCP 升级](../tests/test_mcp_tasks.py)

本机卷容量统计可遍历 Linux 字节文件名，保留按 inode 核实的逻辑大小和分配块数。已验证仅原始字节不同的目录项分别计数、跨重启读取同一报告和含硬链接时拒绝发布。[卷容量验收](../tests/test_volume_usage.py)

本机目录卷备份、恢复、克隆和离线导入现可保留文件系统报告的稀疏空洞。实际双节点测试核对文件内容、分配块、已写入的零数据区和完全稀疏的文件。备份清单沿用逻辑内容摘要，未记录物理区间。格式 133 的旧 Core 创建的备份已在升级后的节点恢复。接收端文件系统及传输方式仍会影响实际占用。[复制范围](core-local.md#查询卷用量) · [验收](../tests/test_volume_clone.py)

## 任务结果保留与回收

Shell 执行历史按当前任务修订分页读取，显示 Core 的 Run、Operation 和结果确认程度。操作者可在启动时启用待执行任务取消，浏览器使用所见修订，和调度器并发时保留已开始的工作。[本机界面和权限验收](../tests/test_shell.py)

- 直接 Task 预备请求使用有期限的私有暂存。主体和节点分别限制请求数与输入总量。提交事务才发布持久输入、Task、Operation、预算及依赖保留关系。相同输入可共用持久内容，其他幂等键继续按各自的请求和期限校验。Unix 验收覆盖配额、主体隔离、过期回收、取消墓碑、事务失败与并发重试，真实格式 95→96 升级保留旧 Task 回执和旧输入引用。[预备请求验收](../tests/test_task_preparation.py)
- 授权失效的暂存在受理处被拒绝，后台分批复核并释放失效范围占用的配额。已验证跨至少四批回收 125 个旧范围请求、保留同正文的其他委托、撤销祖先委托和主体，以及新版启动时清理前一版留下的记录。主体可选择在准入查询中查看暂存用量。[撤权验收](../tests/test_task_preparation_revocation.py)
- 停服后可对旧版 Task 输入做离线引用清点。已使用真实格式 95 的权威状态核对未提交输入、历史 Task、Schedule、AgentSignal、依赖清单与字面引用，验证复制和扫描限额，以及原库和见证的字节保留。命令输出 SQLite 应用表计数供运维核查。[离线清点](offline-rescue.md#离线检查旧版任务输入的引用)

- 本机所有者可按主体和截止时间发现候选。固定分页水位内会逐页检查当前 Task 修订和保留关系，查询仅用制品清单计算候选字节数。预检签发短时计划，执行原子回收最多 16 个已结算的只读结果，保留原 Task 和独立回执。[候选验收](../tests/test_result_eviction_candidates.py) · [批量回滚与重放](../tests/test_task_result_eviction_batch.py)
- 停服后可按精确计划压缩 SQLite 文件并回收空闲页。已用格式 94 和 95 的真实结果驱逐验证物理缩小、见证与原回执仍可核对，以及活跃数据库锁和存储预留拒绝。在 SQLite 已提交压缩 WAL 后强杀进程，独立核验确认原权威可读，并用新计划完成检查点。[操作说明](offline-rescue.md#停服后回收-sqlite-空闲页) · [物理回收与强杀验收](../tests/test_state_compaction.py)
- 所有者可给固定批次预约回收。守护进程重启保持到期时间，授权或启动身份变化暂停原预约。已验证并发取消、到期前新增证据保留、部分写故障回滚、其他到期批次继续执行，以及配置权威存储预留后仍可结算已有预约。真实格式 90→91 升级保留旧结果和手工回收回执。[预约回收验收](../tests/test_delayed_result_eviction.py) · [真实旧格式升级](../tests/delayed_result_eviction_upgrade.py)
- 在途 Workflow、Agent 会话、Task 依赖、网络与恢复观测以及 WorkItem 审核按各自规则保存引用。已验证预检后新增证据会阻止整批回收、删除失败恢复原分块，以及在旧版结果和回执上执行升级。自动保留策略和整个历史账本的压缩仍待开发。[运行协议](core-runtime.md#批量回收任务结果字节) · [真实旧格式升级](../tests/result_eviction_candidates_upgrade.py)

## 工作项查询和备用网口

- 原生 Agent 可查询自己在获准项目内负责的工作项，并根据当前最低优先级选择执行。派发复核项目版本及授权。管理者仅能修改符合条件的就绪工作项，原优先级与审核决定保留在历史中。已验证撤权、并发修改、排队重启和真实格式 88→89 升级。[Agent 验收](../tests/test_agent_assigned_work.py) · [优先级验收](../tests/test_work_item_priority.py)
- 配对 Shell 已支持分页查看应用目录与上架版本、Agent Chat 会话与历史、PsiFlow 项目和工作项。Chromium 验收覆盖跨页、窗口隐藏后的状态清除、撤销当前授权，以及 Chat 在显式启用发送后丢失回执的原消息去重。桌面与 WebUI 的 EditionReady 验收仍待完成。[本地 Shell](core-local.md) · [浏览器验收](../tests/test_shell.py)
- 工作项详情可读取固定修订及对应 Task 制品。下载前复核当前权限与制品摘要。显式启用审核后，获准的独立主体可通过或退回所见修订。真实 Core 和 Chromium 已验证授权撤销，以及审核回执丢失后按原修订核实已落盘的决定。[工作项界面与审核](core-local.md#本机-psios-shell) · [进程验收](../tests/test_shell.py)
- 原生盘已支持按 MAC 绑定 Intel e1000e。真实来宾验收覆盖 IPv4 DHCP 和静态 IPv4、IPv6、双栈，核对经网关的流量、错误 MAC 无地址、损坏配置拒绝升级，以及停机更新保留网络配置和原 Task。物理网卡仍需独立验收。[有线配置](native-disk.md) · [DHCP 验收](../tests/native_dhcp.py) · [双栈验收](../tests/native_static_e1000e.py)
- 本机所有者可对同一个操作主动回退备用网口。已用独立 Linux 网络命名空间验证原地址及真实 TCP 流量在超时前恢复。回执入库故障和守护进程强杀后，D-Bus 只有一次回退调用，网口保留占用直至授权对账。管理链路远程确认与 DNS 变更仍待验收。[NetworkManager 验收](../tests/network_trial_abort.py)

## 本机维护准入

- 本机所有者可持久关闭新 Task 和模型租约准入。已接收 Task 可以继续，已有模型租约可以结算当前工具决定，有精确原操作的核验可使用恢复队列。已验证并发设置、强杀重启、已有审批、真实恢复丢回执、定时调度等待以及 Workflow 后继恢复。格式 92→93 保留原调度模式及已接受工作。服务和卷的安全交接仍依赖各模块的证据。[准入验收](../tests/test_node_work_admission.py) · [升级验收](../tests/node_work_admission_upgrade.py)
- 所有者可按准入修订查看同一事务的 Task、独占和读取锁、模型租约及未知模型结果。已比对真实恢复、流式卷读取、Docker 卷附件、NetworkManager 确认及对账记录。格式 93→94 升级保留维护准入和在途模型租约，原期限结束后仍可核对未知结果。[阻塞快照](../tests/test_maintenance_blockers.py) · [租约验收](../tests/test_maintenance_model_blockers.py)

## 原生安装与停机更新

- 分离账户可通过获批准的安装计划写入空白 Virtio 整盘。真实验收比对完整磁盘字节，连续两次独立 OVMF 启动都核对服务账户、受限状态访问、普通 CLI 和原 Task。[块设备验收](../tests/native_install_virtio.py)
- 新建原生盘可启用独立 Core 服务 UID。OVMF 验收核对普通 CLI、私有状态与见证、受限和普通服务启动、断电恢复及停机试启动和正式候选。验收同时核对安装回执与账户配置绑定，保留原来的 Node 和 Task。[安装配置](native-disk.md) · [原生验收](../tests/native_core_identity.py)
- 可用离线端点诊断核对原生 Core 套接字的 UID、GID 和权限。真实默认账户与分离服务账户的OVMF 来宾检查正常路径、套接字缺失和权限改变，默认来宾还验证符号链接替换。分离来宾通过断电恢复和停机试启动后保持预期登记。[端点验收](../tests/native_disk.py)
- 本机控制台提供 `psiosctl native-status`，无需联络 Core 即可读取本次启动、部署清单和当前挂载的状态与主目录。报告区分清单预期的卷 UUID、内核实际挂载及固件策略。已有原生测试用真实内核数据与安装回执比对结果。[原生诊断](native-disk.md) · [来宾验收](../tests/native_disk.py)
- 原生离线状态可核对当前系统根的挂载身份。真实 OVMF 分别核对旧盘 initramfs 根和 256 MiB tmpfs 根，移开 Core 套接字后仍可查询。[根挂载验收](../tests/native_disk.py)
- 原生容量诊断核对实际 ext4 挂载并报告普通写入者可用空间和 inode。OVMF 来宾中的真实文件写入和释放改变相应计数，移开 Core 套接字后仍能查询。[容量验收](../tests/native_disk.py)
- 原生控制台可独立查询 Core cgroup v2 的预期限额和实际状态。真实来宾在 CPU 配置偏离、OOM 计数增加且守护进程停止时仍能观察内核读数；遮蔽 cgroup 挂载时显示不可用。[资源限额与停服验收](../tests/native_core_limits.py)
- 普通账户可离线查看 IANA 时区，本机管理员可更新显示时区。真实 OVMF 验收覆盖夏令时、正常重启和隔离停机升级，系统 UTC 计时保持独立。[时区验收](../tests/native_timezone.py)
- 原生 UEFI 开发盘可选用 EFI 帧缓冲和 `tty1` 本地文本登录。OVMF 验收通过实际 VGA 画面与 PS/2 键盘登录 `psios`，核对相同的 Core 权威。停机升级保留本地控制台和原 Task，无显示设备时仍可用串口维护。物理键盘、显示设备和桌面会话待独立验收。[本地控制台](native-disk.md) · [原生来宾验收](../tests/native_local_vt.py)
- 原生盘在生产引导启动服务前应用 `/etc/hostname`，制作新盘时可设置，停机升级保留。真实 OVMF 联合验收核对持久文件及内核主机名。旧官方盘升级后应用原配置，管理员修改后重启生效，含 NUL 的配置在登录前触发救援。[主机配置](native-disk.md) · [联合验收](../tests/native_combined_core.py)
- 本机 root 可轮换原生控制台 `psios` 密码。真实 OVMF 验证旧密码被拒绝、新密码在当前引导和断电后均可登录，停机升级保留新凭据、原节点和 Task。[凭据轮换验收](../tests/native_console_password.py)
- 生产引导持久化标准 Linux `/etc/machine-id`。真实来宾验证了同源克隆区分、准备中断恢复、断电后保留和无效 ID 的救援拒绝。正式旧盘升级补建 ID，下一代升级沿用该值。[原生机器标识](native-disk.md) · [来宾验收](../tests/native_disk.py)
- 便携归档中的安装器核验新盘构建回执和镜像，按强制身份与精确审批写入空白整盘。实际 Linux loop 块设备已验证分区先于 GPT 发布、中断对账和禁止重复写入。隔离 Linux 来宾已验证 Virtio 与 PCIe NVMe 的设备身份、拒绝不匹配的批准、全盘回读和两次 OVMF 启动后保留同一 Task。引导时也验证了混接情况下对重复部署和分属两盘的文件系统拒绝挂载。物理安装和跨宿主启动对账仍待验收。[原生安装说明](native-disk.md#安装到空白块设备) · [隔离来宾验收](../tests/native_install_virtio.py) · [混盘验收](../tests/native_storage.py)
- 按构建回执匹配的原生盘已在 Virtio、NVMe、SATA AHCI 上完成 OVMF 引导，核对同一 Node、Task 和主目录。混接控制器时拒绝重复数据或状态、主目录分属两盘的部署。隔离试启动与正式启动使用明确的固件引导优先级。[原生存储验收](../tests/native_storage.py) · [隔离更新验收](../tests/native_staged_update.py)
- 独立构建在目录、文件 mtime 和 umask 不同时生成相同的 initramfs 与未签名 EFI。验收固定部署标识、内核、Core 和配置，逐项比较清单及输出摘要。[重建验收](../tests/native_boot_reproducibility.py)
- 原生签名安装盘、直接停机升级盘和签名试启动盘在挂载持久状态前检查 Secure Boot。真实 OVMF 验收覆盖已登记固件引导、Setup Mode 下主动关机、原盘或试启动覆盖层字节不变，以及固件拒绝篡改的 initrd。[签名盘验收](../tests/native_secure_boot.py)
- OVMF 停机更新从同一源盘快照生成试启动与正式候选，目标 Core 独立核验实际迁移后的状态和见证，通过后发布完整候选目录。真实格式 89→90 验收覆盖运行中源盘拒绝、候选与原盘各自启动、既有 Task 和用户数据，以及原盘和 EFI 变量摘要。签名更新要求原登记证书及试启动固件强制执行。已核验缺少签名、错证书、未启用 Secure Boot 的拒绝，以及候选 UKI 签名与实际引导。自动引导接管和证书轮换仍待开发。[停机更新说明](native-disk.md#试启动后发布停机更新候选) · [OVMF 验收](../tests/native_staged_update.py) · [签名验收](../tests/native_signed_staged_update.py)
- 本机操作者可在私有持久目录批准 OVMF 候选盘的首次正式引导。已验证启动前持久记录、来宾本地认证、正常关机、磁盘回读和原数据。控制器强杀后的真实验收确认子进程退出，同一计划保持待核实且停止再次启动。签名候选已验证正式引导的 Secure Boot 证据及关闭时的挂载前拒绝。物理固件切换仍待开发。[首次引导说明](native-disk.md#核验受管候选盘的首次正式引导) · [强杀验收](../tests/native_activation.py) · [签名首次引导验收](../tests/native_signed_activation.py)
- 私有选择记录可接管已验证的 OVMF 部署，保留原候选和前代。真实普通来宾验收完成格式 89→90→95 两代更新、旧代隔离、指针提交前强杀及精确计划恢复，并读回原 Task 和主目录。真实签名来宾核验已选盘 Secure Boot 与新启动标识。控制器持有 Linux 源映像锁时，另一 QEMU 进程无法获取该映像。启动结果不明时需人工核查。[受管选择](native-disk.md#选择并启动已验证的受管部署) · [两代验收](../tests/native_selection_successor.py)
- 原生盘将部署程序与启动脚本压缩后写入原 EFI 分区。使用同一组 Core 和内核输入，从早期未压缩盘停机升级后，OVMF 来宾保留节点、Task、主目录文件和本机 MCP 调用能力。[部署文件核验](../tests/test_native_ramfs.py) · [原生启动验收](../tests/native_disk.py)
- 接管复制中断时可按原批准清理对应未发布的部分副本。普通及签名 OVMF 验收均用真实强杀确认部分复制清理、精确再采用、正常来宾关机后证明落盘，以及无需再次启动的选择指针对账。改变暂存目录身份或 EFI 变量、提供错误批准均被拒绝。[恢复验收](../tests/native_selection_recovery.py)

## Agent Artifacts 应用化进度

- 本机上传可绑定原始精确委托。实际 Unix 验收用 SQLite 写入故障和进程强杀验证撤权时阻止分块及发布、清理回滚和重启回收，保留其他有效委托、已发布制品和原幂等回执。格式 96→97 升级保留旧未绑定上传的原偏移及重新授权续传行为。[绑定上传验收](../tests/test_bound_artifact_upload.py)

- 本机授权主体可分块暂存和发布通用字节，按提交偏移继续中断的上传。下载核对原始摘要，回收需要独立权限。原生 Agent 的成功模型会话可以将最终摘要发布为带模型、Skill、Provider 和租约来源的制品。已验证断线、重启、重复请求、配额、授权撤销及事务失败。[上传验收](../tests/test_artifact_ingress.py) · [模型输出发布验收](../tests/test_session_output.py)
- `PsiOSLocalOciInstallV1` 适配器可从固定制品准备本机镜像安装或新版本暂存。批准后由 Docker 验证并运行镜像。实际验收覆盖模型输出生成声明、切换和回滚、退役后回收字节，以及持久卷和备份恢复。Agent 可按应用授权读取版本历史。[OCI 端到端验收](../tests/oci.py) · [应用与制品接口](core-runtime.md#从本机制品准备-oci-安装)
- 本机所有者可以登记和撤销 Ed25519 发布者公钥，从指定 Docker 引擎按完整摘要捕获镜像。签名 V2 声明将归档纳入安装及暂存审批，任务和 Release 持有归档，退役后可按引用关系回收。真实 Docker 验收覆盖签名验证、撤销、归档损坏时拒绝启动及清理已创建容器。经单次审批可把有效归档导入经典 Linux amd64 Docker 缓存。强杀验收确认原导入请求及检查点可独立核实并结算，缺失观测保持未知，进程重启后禁止重放。[签名与版本验收](../tests/oci.py) · [归档与恢复验收](../tests/oci_restore.py)
- 镜像归档支持文件上的有界流式捕获、分块读取、独立核验和精确摘要恢复。默认单次上限为 8 MiB。管理员可在节点设定更高上限，每次捕获经审批可使用最多 128 MiB。派发按批准容量预留节点级临时空间。真实 Docker 验收覆盖两次 16 MiB 捕获并发、第三次保留审批等待、普通任务继续执行，以及取消释放容量后推进原请求。[较大归档](../tests/oci_capacity.py) · [并发暂存](../tests/oci_capture_staging.py) · [独立救援](offline-rescue.md)
- WI-028 的 `AT-AIF-001`～`010` 产品验收仍待执行。缺口包括完整跨 Agent 产物接口、外部 Agent 从产物提交到安装的联合验收、OCI 以外的适配器、浏览器隔离交互预览、注册表或远端来源信任链，以及通用应用发布和更新流程。[通用产物接口](v1/docs/09-agents-models-protocols.md#911-agent-通用产物接口) · [应用化设计](v1/docs/07-applications-packages-gui.md#6-agent-artifacts-作为应用安装)

## Agent 会话与模型结算

- 原生 amd64 盘已验证独立构建的静态 CPU 推理引擎。真实无网卡 OVMF 来宾通过 Unix socket 执行直接与队列盘点 Task，结果与来宾的启动 ID 和内存一致。引擎停止后可重放原回执并继续传统管理，正常重启后保留权重和 Task。[构建及部署](local-inference.md#在原生-amd64-磁盘中运行-cpu-推理) · [联合验收](../tests/native_local_inference.py)

- 本机 Shell 的 Agent Runtime 使用当前主体权限分页读取会话状态、轮次、模型、Skill 和最近任务。详情将同一会话修订的调用次数、模型租约时长和提供者报告的 Token 汇总展示。真实 Core 与 Chromium 验收覆盖跨主体读取拒绝、分页、修订变化、授权撤销和窗口清空。[运行会话界面](core-local.md#本机-psios-shell) · [浏览器验收](../tests/test_shell.py)
- `psios-mcp` 支持 2025-11-25 和 2026-07-28 两版 STDIO。工具使用当前 Agent 授权执行原生 Task，可读取系统状态、资源压力、明确绑定的卷及已登记的 systemd 服务。现代轮询式 Tasks 使用持久调用键恢复原 Task，并保留句柄有效期间的结果。验收覆盖两版官方 Python 客户端及官方 TypeScript Tasks 扩展、守护进程强杀后的重连、取消、撤权、格式升级和结果回收。MCP HTTP OAuth、任务推送和远端接管仍待开发。[运行说明](core-runtime.md#现代-mcp-tasks) · [任务验收](../tests/test_mcp_tasks.py) · [真实卷与服务](../tests/test_mcp_bound_read_tools.py)
- 会话可按配置将最近的有界工具结果纳入模型上下文。Core 在原模型租约上固定会话修订、上下文摘要与实际制品引用。已验证升级保留旧租约、内容过期后的授权修复、截断和引用模式。[模型上下文](../tests/agent_context_upgrade.py) · [结果材料验收](../tests/test_agent_tool_context.py)
- 本机推理请求只传入目标、固定 Skill 指令、获准工具和有序观察。独立会话的等价首轮产生相同请求，Core 的原引用和摘要继续用于授权及恢复。禁网环境连续两次使用固定 SmolLM2 权重完成直接和队列推理。Unix HTTP 故障验收覆盖输出达到上限、进程重启及原失败回执重放。[实际模型验收](../tests/local_inference.py) · [严格结算验收](../tests/test_model_provider_outcome.py)
- Provider 私有暂存现在按原始字节校验待投递决策。进程验收覆盖强杀后修改终结摘要中的一个比特、核对 Session 和预算保持原值，以及恢复已核验副本后完成投递。已用旧版 CLI 验证跨版本接续和降级时保留未决文件。[恢复与兼容验收](../tests/test_runtime.py)
- 模型版本可启用严格结算。Provider 报告请求发送前失败或结果未知，Core 保留原租约和结算修订。确认未发送时，所有者可按原会话修订和剩余预算恢复。发送后失联或 Provider 进程终止时，会话停止自动重新推理。已通过真实 Unix socket HTTP 传输、响应丢失、进程强杀和旧租约升级验收。云提供者独立提供的幂等键、计费对账和多节点接管待开发。[API 验收](../tests/test_model_inference.py) · [Provider 传输验收](../tests/test_model_provider_outcome.py)
- 原严格租约的 Provider 可把迟到决策记录为摘要证据。真实 HTTP 验收覆盖直接与队列领取、两次传输丢失、Core 强杀恢复、撤权与替代授权、离线引用核验，以及格式 94→95 后沿用原签发证据。原任务、会话结局和已扣额度随各自账本保留。[迟到证据](../tests/test_model_late_decision.py) · [升级验收](../tests/model_late_decision_upgrade.py)

## 受管服务调用与恢复

- `service.logs_since` 可从本次启动的准确日志游标按页续读。真实 systemd 验收覆盖 43 条日志跨页、守护进程强杀后继续、页尾追加、错误游标与撤权。格式 91→92 升级保留既有尾读制品，续读使用独立授权。尾读和续读在发布前复核权限，迟到回执只记录结算状态。[真实日志验收](../tests/service_journal_since.py)
- 宿主适配器在同一截止时间内读取标准输出和错误流。真实 Linux 子进程验收覆盖子进程退出后继承管道仍然打开的情况，并验证采集可在截止时返回。真实 systemd 和 NetworkManager 回归保留原操作结果及对账行为。[进程采集验收](../crates/psios-core/src/command.rs) · [网络回退验收](../tests/network_trial_abort.py)

- 格式 69 在调用 systemd 前将批准、一次性使用、原操作和服务修订绑定到持久检查点。检查点失败时未发出宿主命令，可经重新审批重试。已提交检查点但丢失回执时保留服务占用，允许以同次 Linux 启动及相同管理器范围和 UID 的新观测结算。已用真实用户 systemd 验证启停、重启、检查点写入失败、守护进程强杀，以及格式 34 和 68 的在途启动跨升级。其他宿主管理员可独立改变 unit，Core 的回执记录已核实的状态。[启动与停止](../tests/services.py) · [重启与核验](../tests/service_restart.py) · [在途升级](../tests/service_dispatch_upgrade.py)

## OCI 恢复与网络状态

- OCI 创建回执写入后、启动检查点写入前发生 Core 中断时，本地所有者可用原有独立任务核验并审批清理同一容器。真实引擎验收覆盖 Core 替换后接续原任务、删除回执再次丢失、外部删除和容器替换。应用及卷占用只在确认原容器删除后释放，原卷数据保留。[创建恢复验收](../tests/oci_create_intent.py)
- OCI 请求创建和启动容器前核对 Docker 的内置 seccomp 策略。cgroup v2 上通过固定的进程身份检查实际 seccomp、`no_new_privs` 和 capabilities，并据此核验待对账的启动及重启代次。原生来宾已验证禁用默认隔离的真实引擎在创建前被拒绝，正常引擎的内核观测可用于丢回执对账。[实际隔离与恢复](../tests/oci_recovery.py)
- OCI Release 可声明有界的 `/run`。真实 Docker 内核验收覆盖应用 UID、0700 权限、挂载限制、`ENOSPC`、`/tmp` 独立可写，以及停止、重新启动和回退后的目录状态。此组合已在使用独立 ext4 根的受信任 Docker 测试来宾中验证。独立迁移验收保留既有 Release 与 Task。[运行目录](core-runtime.md#重启正在运行的-oci-实例) · [OCI 验收](../tests/oci.py)
- OCI 停止和重启都记录持久命令检查点。停止回执丢失时，可在独立核实原容器已退出后授权清理，始终保留原应用和卷占用，直到观测证实容器已消失。真实 Docker 已验证普通队列满、停止与删除回执先后丢失、重启检查点失败、原审批和占用核验。应用日志按专门授权读取，停止后保留有界私有尾部。[OCI 与卷回归](../tests/oci.py) · [停止故障](../tests/oci_recovery.py) · [重启核验](../tests/oci_restart.py)
- 注册网络探针可发布有持久证据的状态和生命周期事件。本机 TCP/DNS 验收覆盖状态变化触发 Schedule、撤权后阻止后续连接、跨命名空间重置、证据回收和保留原授权范围的旧格式升级。精确 Watch 支持 200 字节的资源筛选，游标仍满足 v1 长度契约。已验证确认位置经历重启、作用域回收及授权变化后可用同一筛选恢复。[网络探针状态](../tests/test_network_probe_state.py) · [精确作用域](../tests/test_bounded_watch_scopes.py)

## 2026-11-26 审计快照复核

审计基于 `262f92e`。以下记录对应 `main` 的 `643cbf0`，所列变更均在该快照之后进入主线。

| 项目 | 主线行为 | 主要证据 |
| --- | --- | --- |
| A-01 | 备份和恢复核对卷根权限及时间。启用 `backup_user_xattrs` 后保留受限的 `user.*` 属性，激活核验覆盖属性或权限变化。ACL 和其他扩展属性命名空间会被明确拒绝。旧备份以原清单可证明的范围为准。 | [权限与属性测试](../tests/test_backup_user_xattrs.py) · [集成变更](https://github.com/jyxxe/PsiOS/pull/276) |
| A-02 | 有权主体可在确认损坏及原保留关系后放弃 Task 结果或本地上传，释放逻辑配额并保留原证据。 | [损坏、回收与强杀](../tests/test_artifact_abandonment.py) |
| A-03 | 拒绝、过期和归档释放活动会话或待处理邀请的名额，历史独立保留。 | [会话准入](https://github.com/jyxxe/PsiOS/pull/251) |
| A-04 | 时间调度、资源事件调度及 Workflow 可让出被单个主体占满的顺位。继续使用原触发位置和任务键。 | [时间调度](../tests/test_schedule.py) · [资源事件](../tests/test_resource_event_schedule.py) · [工作流](../tests/test_workflow.py) |
| A-05、A-06 | 命令截止时间覆盖输出管道退出等待，采集失败仍回收子进程。 | [执行器测试](../crates/psios-core/src/command.rs) · [修复](https://github.com/jyxxe/PsiOS/pull/178) |
| A-07、A-10 | 打包后的 systemd 服务允许已登记的 TCP 和 DNS 探针使用 IPv4/IPv6。IPv6 验收根据配置或内核选路核对实际源地址。 | [包及 IPv6 修复](https://github.com/jyxxe/PsiOS/pull/248) |
| A-08 | `volume.files` 原样接受上一页发出的合法 UTF-8 名字作为游标，验证覆盖控制字符、255 字节文件名和重启。 | [实际目录](../tests/test_volume_file_page.py) |
| A-09 | 原生离线核验和试启动升级接受有界的核验复制预算，标准核验不会再卡在固定 64 MiB。 | [原生升级验证](https://github.com/jyxxe/PsiOS/pull/250) |

附录 R-01 的直接会话和 Task 开启入口也已使用一致的 Model 与 Skill 范围核验。[会话目标授权](https://github.com/jyxxe/PsiOS/pull/253)

## 如何复核

每次合入后可在相应提交的 Actions 中查看各项作业。Linux 作业运行契约、进程故障、真实 Docker 和 systemd 测试；host-package 实际安装并升级；guest-boot 使用该次打出的包启动虚机。独立工作流用 Alpine 构建，在断网的非特权用户空间执行系统测试，随后为主线归档签发证明并在禁网环境核验。主线的 package-provenance 在 .deb 对应的检查通过后签发证明，verify-provenance 独立核验并测试被更改的包将被拒绝。单项通过仅覆盖脚本中的平台与故障条件。v1 原始包的校验报告记录文档一致性，保留在其发布目录内。[宿主 CI](../.github/workflows/core.yml) · [独立 Core CI](../.github/workflows/portable.yml) · [主线运行记录](https://github.com/jyxxe/PsiOS/actions?query=branch%3Amain) · [验收规范](v1/docs/15-acceptance-and-evidence.md)
