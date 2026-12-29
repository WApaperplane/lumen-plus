# Track-A 执行方案：QEMU RAM-only 加载 BULB.TXT → LUMEN.LMD → SDLUT.LMD

日期：2026-12-28（UTC+8）
项目：`E:\S5M2\lumen-plus`（WSL：`/mnt/e/S5M2/lumen-plus`）
模拟器：WSL NXKS2 `/root/s5m2-v37`，QEMU 9.2.4，原厂镜像 `work/review/stock.raw`
原厂镜像 SHA-256：`55be4be485cb899425c04c7a834eaaec0c33982166137d545f0d4a5c0ca241fb`

## 1. 目标与安全边界

在模拟器 RAM 内和独立虚拟 SD 卡上验证：

1. `BULB.TXT`（轨 A 桥接器）从 SD 读取 `/LUMIX/LUMEN.LMD`，校验并加载到 Slot 4（`0x102A00000`），调用 `mod_main`。
2. `LUMEN.LMD` 通过桥接器的 DFS/文件接口读取 `/LUMIX/MODS/LIST.TXT` 和 `/LUMIX/MODS/SDLUT.LMD`。
3. `SDLUT.LMD` 枚举 SD 上 `LUTS` 目录，按需读取测试 `.cube`，启用、切换、拒绝损坏 cube，退出/重启恢复原厂。

严格遵守：只操作模拟器 RAM 和独立虚拟 SD 卡镜像；不上真机、不碰物理卡；不写 NAND（不加 `--nand-writeback`，每轮核对 `stock.raw` 前后摘要）；不修改签名验证；不操作或披露密钥；不研究绕过密码学保护；不转派、不上传本地内容。

## 2. 入口核查结论（基线）

- **完整轨 A 入口（真机 Service Mode）**：原厂 Service Mode 的 USB op `0x66` 触发 Stage-1 cave loader，从 SD 读 `\BULB.TXT` 到 `0x1C4400000`、切换 4 MiB 栈（SP `0x1C4BFFFF0`）并调用 payload；返回后恢复原厂 handler。上游 `/root/s5m2-v37/emulator` **没有实现 Service Mode / op 0x66 / BULB.TXT 加载器**。
- **项目现有 `mods/verify_qemu.py coldboot` 入口**：用于 L3 插件回归时依赖修改后的 NAND 和 L1 loader/sd_loader 注入（改 `06_compress_pr` 并写 NAND 镜像），属于本任务禁止路径；只作为对照，不用于本轮验收。
- **`mods/bulb_bridge/test_bulb_bridge.py` 与 `mods/plugins/sd_lut/test_sd_lut.py`**：使用 host/baremetal mock 文件表与内存窗口，验证桥接逻辑、LMOD 头/CRC、LUMEN 菜单逻辑和 SDLUT 解析/开关状态机；**不能证明整机 RTOS 上下文、真实 DFS 路径、真实 SD 读取、真实 QEMU LCD 菜单渲染**。
- **本任务采用的正常 RAM 调试入口**：上游 `emulator/run.sh --camera-ui --boot-from-nand --nand-raw stock.raw --sd-image <虚拟卡>` 原生冷启动，加上游 QEMU 自带 GDB stub（`-gdb`）在 RTOS 已启动后向 RAM 写入 `BULB.TXT` 并从 `0x1C4400000` 调用桥接器；不修改模拟器源码、不写 NAND。通过 QMP 截屏/读 RAM、GDB 断点/寄存器恢复完成验证。
- **覆盖范围标注**：如果 GDB RAM 入口跑通，结论是“正常 RTOS 上下文中的 RAM-only 桥接加载、LUMEN Core 与 SDLUT 整机 UI/真实虚拟 SD 读取验证”；**不覆盖**“原厂 Service Mode op 0x66 的 USB 触发与 Stage-1 cave loader 本身”。若 GDB 入口不能在不破坏 RTOS 的前提下成功调用，则停在该处，保留日志并明确阻塞，不宣称完成。

## 3. 基线输入（待逐项记录 SHA-256/大小）

- 项目现有包：`work/build/sd_photo_pack/`
  - `BULB.TXT`
  - `LUMIX/LUMEN.LMD`（Slots 4 固定加载，LMOD v1 头）
  - `LUMIX/MODS/LIST.TXT`
  - `LUMIX/MODS/FLSHFST.LMD`（LMOD v1）
  - `LUMIX/MODS/SHUTTER.LMD`（LMOD v1）
  - `LUMIX/MODS/SDLUT.LMD`（LMOD v2 reloc）
  - `LUTS/`（空，需放入小型合法 cube）
- `mods/bulb_bridge/{bulb_bridge.c,bulb_bridge.ld,build_bridge.py,test_bulb_bridge.py}`
- `mods/sd_loader/{lmod_api.h,lmod_check.h,core_api.h,core_main.c}`
- `mods/plugins/sd_lut/{sd_lut.c,build_plugin.py,README.md,test_sd_lut.py}`
- 上游模拟器：`/root/s5m2-v37/emulator/run.sh`、`qemu/s5m2.c`、`tools/make-sd-card.py`
- 项目 FAT32 工具：`tools/packaging/fat32_image.py`（离线读写 MBR/FAT32 镜像，不调用系统格式化）

## 4. 执行步骤

1. **基线构建与摘要**
   - 记录原厂 `stock.raw`、现有包文件、虚拟卡、桥接和插件构建产物的大小与 SHA-256。
   - 如需要，在独立目录运行上游 host/baremetal 测试作为参照，不将结果计入整机端到端。
2. **独立虚拟 SD 卡**
   - 用上游 `make-sd-card.py` 创建独立 4 GiB 稀疏卡镜像，再用项目 `fat32_image.py` 写入 `sd_photo_pack` 内容。
   - 放入最小测试 cube：identity cube 和明显通道变换（如 R/B 或 RG 偏移）合法 3D LUT；再放入一个截断/损坏 cube；记录路径与摘要。
   - 从镜像回读并核对所有文件字节/CRC，确认无物理卡参与。
3. **原厂基线启动**
   - WSL 启动 `emulator/run.sh --camera-ui --display none --boot-from-nand --nand-raw /root/s5m2-v37/work/review/stock.raw --sd-image <card>`，QMP 打开原厂菜单与预览，保存截图，确认无 `BULB/LUMEN/SDLUT` 影响。
   - 记录进程、退出状态、NAND 前后摘要。
4. **RAM 加载与调用 BULB**
   - 使用上游 QEMU GDB stub 连接，选择 RTOS vCPU，安全保存寄存器；把 `BULB.TXT` 写入 `0x1C4400000`（PA `0x4C4400000`），设置 SP `0x1C4BFFFF0`、LR/PC 及清零 Tier-2 状态区。
   - 让桥接器执行并等待返回；读取 `0x102900000` 的 LMOD 状态、返回码、日志、加载大小/入口/hash；恢复原 vCPU 寄存器，确认相机进程继续。
   - 记录实际 `BULB.TXT` 加载是否来自 RAM 注入而非 SD op 0x66；记录桥接器内部 `file_read` 路径与 SD 读取证据（状态日志/内存/功能结果）。
5. **LUMEN 与 SDLUT 实测**
   - 验证 LUMEN 读取 `LIST.TXT`，加载 `FLSHFST`、`SHUTTER`、`SDLUT`；从 Core ledger 读 `list_found/listed_count/loaded_count/failed_count`、每个插件记录（name/load_va/code_size/crc32/init_rc/status/patches）。
   - 打开 Lumen 原厂 Fn/我的菜单入口（按已存卡绑定；必要时先用原厂菜单设置 Q 键绑定），截图拍摄分类及 SDLUT 子页，执行启用 identity cube。
   - 对 identity 与明显变换 cube 切换，读取 SDLUT 内部状态、RGB 缓冲/活跃 LUT 内容或版本键/虚标题，证明真实读取所选 `.cube` 而非模拟色条；如仿真 ISP 不支持真实图像，只报告内部参数/缓冲与菜单证据，不假称真实 ISP 成像。
   - 选中截断 cube，确认返回错误且当前 LUT/活跃缓冲/generation 不变。
   - 插件管理禁用 SDLUT 并重启/重新加载，确认 Core 正常加载其余插件、菜单禁用/状态为 7；再退出/重启，确认原厂状态恢复（不写 NAND，重启使用同一原厂镜像）。
6. **收尾与报告**
   - 每轮结束检查 QEMU/主机进程退出、临时日志、`stock.raw` 前后 SHA-256。
   - 记录任何最小补丁（仅独立目录，不改共享源码）及所有命令/日志/截图。
   - 生成 `evidence/track-a/REPORT.md` 与结果矩阵，逐门禁写 PASS / PARTIAL / BLOCKED 及实际覆盖范围。

## 5. 门禁矩阵（据实填写）

| 门禁 | 预期证据 | 初始状态 |
|---|---|---|
| G1 原厂基线可冷启动、虚拟 SD 可读 | QMP 截图、日志、NAND 摘要 | PENDING |
| G2 桥接产物与 LMOD/ABI 核对 | 摘要、readelf/头字段、状态 | PENDING |
| G3 RAM 注入并调用 BULB.TXT | GDB 调用记录、返回码、LMOD 状态 | PENDING |
| G4 LUMEN 从桥接 DFS 读取并加载 | Core ledger、插件记录、日志 | PENDING |
| G5 Lumen 菜单 + SDLUT 菜单实机渲染 | LCD 截图、S5UI 状态 | PENDING |
| G6 真实 SD 读取与 LUT 启用/切换 | 状态/缓冲对比、路径、版本键 | PENDING |
| G7 损坏 cube 保持当前 LUT | 返回码、前后 buffer/CRC/generation | PENDING |
| G8 禁用/缺 SDLUT 时 Core 正常 | 清单、加载计数、菜单状态 | PENDING |
| G9 退出/重启恢复原厂、NAND 未变 | 重启截图/ledger、SHA-256 前后一致 | PENDING |
| G10 覆盖范围与差异说明 | REPORT 明确非 Service Mode op0x66 | PENDING |

## 6. 已识别阻塞与降级路径

- 上游 QEMU 无 Service Mode/op 0x66/Stage-1 cave loader：若要用可复现 GDB RAM 调用，报告中将标注“整机 RTOS RAM 调试入口”，不冒充原厂 Service Mode。
- 若 GDB 调用干扰 RTOS 调度（无法执行阻塞型 DFS 或恢复后相机不稳定）：记录具体失败日志并转为仅桥接/插件可证部分，未通过门禁保持 BLOCKED/PARTIAL。
- 虚拟卡制作只用普通镜像文件与项目离线 FAT32 工具，不执行系统级磁盘格式化/分区命令。