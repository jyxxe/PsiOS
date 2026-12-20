PsiOS 独立 UEFI 开发盘安装工具（amd64）

准备经主线构建证明核验的完整 psios-core-linux-amd64.tar.gz。
在私有目录解包，进入解包目录后先核验文件。

    sha256sum --strict --check SHA256SUMS

在 Linux 上预览新盘容量只需 Python 3.11+。在此目录运行以下命令。

    python3 -B native/create.py --preview-layout --state-mib 256 --home-mib 96

按状态分区 256 MiB、主目录分区 96 MiB 计算，整盘容量为 419 MiB。
输出列出各分区的起点及大小。若要按此布局建盘，在建盘命令中也传入
--state-mib 256 --home-mib 96。

实际建盘还需 GNU cpio、isoinfo、GNU GRUB 的 x86_64-efi 模块、mtools、
mkfs.fat、sfdisk、e2fsprogs 和 openssl。从 rescue/base.json 所列来源
取得固定内核 ISO，下载结束后可以断网。
ARCHIVE 和 KERNEL_ISO 分别是已核验完整归档与内核 ISO 的绝对路径，
VERIFIED_CORE_SHA256 是上述完整归档核验后记录的 SHA-256。

    umask 077
    openssl passwd -6 > operator.hash
    python3 native/create.py node.raw --kernel-iso "$KERNEL_ISO" \
      --core-archive "$ARCHIVE" --core-sha256 "$VERIFIED_CORE_SHA256" \
      --console-hash operator.hash > node-build.json

将 node-build.json 保存在节点外。首次启动前可核对 initial_image_sha256，
启动后可核对 /psios-deployment.json 的 SHA-256 和记录的 Core 修订。
新盘可传入 --usb-inventory，启用 PCI xHCI 枚举并将新增 USB 设备保持未授权。
停机升级沿用构建回执中记录的 USB 配置。
新盘可用 --state-mib 与 --home-mib 分别设置状态分区和主目录容量。
默认及最小容量为 192 MiB 和 64 MiB，整盘上限为 8192 MiB。
构建回执和来宾部署清单记录 geometry_mib。

本目录的 bundle-layout 声明原生工具的归档结构。新源版本中的顶层
常规文件随选定提交全部封装并列入 SHA256SUMS。较早版本沿用原有
文件清单，以便重建既有归档。

新盘也可用 native/install.py 安装到空白 Virtio、PCIe NVMe 或
具有可核验序列号和 NAA WWID 的 SATA AHCI 块设备。
在本机 root 权限下运行 plan，核对序列号、分区和回执摘要，以其
plan_digest 运行 apply。inspect 可核对原设备的持久安装回执。
默认要求精确匹配工厂盘容量。plan --allow-larger-target 可为较大空白盘
生成单独的部署摘要，把备份 GPT 移至末尾，其余容量留空。
详细操作见 docs/native-disk.md 的「安装到空白块设备」。

生成新盘时同时传入 --core-cpu-millicores、--core-memory-mib 和
--core-pids-max 可为 psiosd 及其子进程配置 cgroup v2 硬限额。
来宾分别强制 CPU、内存及线程数限额，Core 的 swap 上限为零。
监督进程与串口登录会话在该 cgroup 之外。构建回执格式 6 记录
core_limits，停机升级继承这些限额。

构建器以当前用户创建全新的 GPT raw 文件。其内核和早期用户空间来自
核验过的 ISO。每个节点分别生成新盘并设置自己的凭据。需要本机 root
管理时可另用 openssl passwd -6 创建私有摘要文件，通过
--root-console-hash 单独设置；默认锁定 root。

为每个节点复制标准 4 MiB amd64 OVMF 变量文件。使用独占的系统盘和
变量文件启动，串口登录用户名为 psios。示例使用 QEMU 的标准 OVMF 路径。

    cp /usr/share/OVMF/OVMF_VARS_4M.fd node-vars.fd
    qemu-system-x86_64 -nodefaults -no-user-config -machine q35 -m 768 -smp 2 \
      -drive if=pflash,format=raw,unit=0,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd \
      -drive if=pflash,format=raw,unit=1,file=node-vars.fd \
      -drive if=virtio,format=raw,file=node.raw -boot order=c,strict=on \
      -display none -serial stdio -monitor none -nic none

构建时加 --local-vt 可让 psios 在本机 tty1 使用同一密码登录。需要
unsquashfs 提取固定内核的 EFI 帧缓冲模块。运行上述 QEMU 示例时可将
-display none 替换为 -device VGA,addr=0x2 -display gtk。串口仍可用于维护。
构建回执格式 14 记录本地控制台，停机升级沿用该配置。

登录后可执行 psiosctl whoami。含 psios-mcp 的独立 Core 归档也将
/bin/psios-mcp 纳入部署清单。STDIO 客户端凭独立 Agent 凭据和委托
按需启动该程序。使用早期归档建盘时保留该归档提供的程序。外部只读核验使用同一归档的
rescue/inspect.py，选择 --partition 2 --state /psios --uid 1000。
使用 --separate-core-owner 制作的盘记录 SeparateOwnerV1；救援时使用 --uid 1001。
可用 --secure-boot-key、--secure-boot-cert、--efi-stub 和 --efi-stub-sha256 构建由目标 UEFI 已登记证书签名的统一内核镜像。需要 ukify、sbsign、sbverify 和 OpenSSL。密钥文件须为构建者私有文件。签名证据位于回执的 secure_boot 字段，离线升级沿用同一证书。

救援参数见 rescue/README.txt。本开发盘的验收范围是 amd64 UEFI 虚机。
每次开机从空的 /tmp 开始，供普通账户写入，容量为 32 MiB 和 4096 个
inode。持久用户文件可放在主目录。
在启用网络的未启动新盘上，可通过 --ssh-authorized-key operator.pub
启用 Ed25519 公钥控制台。连接前从串口核对 /run/psios-ssh/host-key.pub
的指纹。重启和停机升级保留主机密钥。详情见 docs/native-disk.md。
启动检查失败时，串口报告失败阶段，系统关闭已挂载的持久分区后停机。
可从 virtio-blk、PCIe NVMe 或 SATA AHCI 磁盘引导并附加数据盘。启动阶段
按部署 UUID 选择同一系统盘上的状态与主目录分区。部署身份重复或分区
分属不同磁盘时会拒绝启动。
首次启动会在私有暂存区创建并检查状态与见证，然后发布两个目录。
初始化期间断电后可再次启动，以恢复该次初始化。

生成新盘时可用 --dhcp-mac 指定一个 virtio 网口并启用 IPv4 DHCP。
为虚机提供同一 MAC 的网口。该配置管理此网口的 IPv4 地址、DHCP
租约路由和运行时 DNS。支持选项 121 的直连和经网关路由。普通账户可使用 busybox ip -4 addr show、
busybox ip -4 route show 和 cat /etc/resolv.conf 查看。

新盘也可用 --static-mac 和 --static-address 配置没有 DHCP 的网口。
--static-gateway 可指定同子网网关，--static-dns 可指定最多三个服务器。
可独立或同时指定 --static-ipv6-address、--static-ipv6-gateway 和
--static-ipv6-dns。两个地址族使用同一个网口，合计最多三个 DNS 服务器。
IPv6 网关可以是链路本地地址。系统先等待 IPv6 重复地址检测，再配置
默认路由。双栈配置成功后一次性发布 DNS。
该配置写入 root 私有文件，网络状态保存在 /run/psios-network/status。
静态 IPv4 盘使用格式 4 回执，静态 IPv6 与双栈盘使用格式 5 回执。
可用 --slaac-mac 为新盘绑定 Virtio 网口并接收 IPv6 路由器通告。
--slaac-dns 可设显式 IPv6 DNS。此模式使用格式 10 回执，停机更新沿用原配置。
签名盘的证书信息在 secure_boot 中。

升级已初始化的三分区开发盘时，先停止虚机，保留原 raw 磁盘、EFI
变量文件和可信的构建回执。使用目标版本的归档和安装器，另需 qemu-img
及 qemu-system-x86_64。准备一份新的候选盘。

    python3 native/create.py next.raw --upgrade-from node.raw \
      --previous-receipt node-build.json --kernel-iso "$KERNEL_ISO" \
      --core-archive "$ARCHIVE" --core-sha256 "$VERIFIED_CORE_SHA256" > next-build.json

构建器核验原启动文件、文件系统和 Core 权威，待重放的 ext4 内部
日志在限额副本中处理。新盘沿用原节点身份、
配置和账户。保留原盘及其 EFI 变量，使用变量文件的副本启动候选盘。
升级尺寸取自已核实的原盘布局。版本 1 回执使用 323 MiB 布局。
较大目标盘的首次停机快照升级需要 --source-size-bytes，取值来自原
安装计划的 deployment_image.size_bytes。候选回执保留实际容量和分区。

普通 OVMF 原生盘可用 native/stage_update.py 从一次源盘快照生成并核验
隔离试启动。在目标 Core 独立验证迁移与见证后，它发布正式候选盘、构建
回执及分阶段回执。详细参数见该命令的 --help 和 docs/native-disk.md。

native/activate_update.py 可核验普通 OVMF 候选盘的首次正式引导。
由普通宿主操作者在私有持久目录保存计划，使用该次批准和来宾 root
控制台凭据启动候选副本。准备阶段中断时，在原目录重试同一条 plan
命令可补齐材料并取得原计划摘要。inspect 区分 Preparing、已验证引导和
待核实的启动。
核对候选盘的部署清单和节点身份后再恢复工作。原盘与候选盘只启动
其中之一。验收失败可关闭候选盘并启动原盘。已有业务写入时，先处置
候选盘内的新状态与外部效果。

native/select_update.py 可在受管目录接管完成首次验证的 OVMF 部署。
它按回执精确批准保留私有选择，随后通过 boot-selected 确认新启动、
来宾 Core 与干净关机。检查受管目录时若发现结果不明，需人工核查。
详细命令和回执说明见 docs/native-disk.md。

可在升级命令加 --trial-boot 生成独立的试启动盘。保留原盘停机，
以试启动盘作为只读后备文件创建一次性 qcow2 覆盖层，并给 QEMU
传入覆盖层、原 EFI 变量文件的私有副本和 -nic none。签名试启动
使用原证书及原有固件信任配置。试启动会执行实际迁移、卸载文件系统
并关机。串口的 PSIOS-TRIAL/1 JSON 状态须为 Ready，且部署摘要
须与试启动回执匹配。试启动模式不启动持久服务、Core API、调度
或网络。正式接管时仍从停机原盘另建正式候选。

离线 Flatpak 验收

tests/native_flatpak_runtime.py 接受已核验 SHA-256 的独立 ext4 夹具。
介质标签为 PSIOS_FLAT_QA。它包含真实 Flatpak 用户空间、名为 psios
且 UID 为 1000 的账户、org.psios.Diagnostics 系统应用，以及空的
dev、proc、sys、run、tmp、home 和 .previous 目录。应用成功时输出
PsiOS diagnostic fixture。

测试以只读方式挂载夹具，在私有挂载命名空间运行该应用，然后核对
Core 身份、原生盘的干净关机和夹具摘要。夹具单独提供运行时，默认
开发盘继续使用原有启动内容。
