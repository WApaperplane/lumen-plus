# Track A — S5M2 V3.7 QEMU 整机 RAM 验证报告（Lumen + SDLUT）

- 项目：`E:\S5M2\lumen-plus`（WSL：`/mnt/e/S5M2/lumen-plus`）
- 模拟器环境：WSL `NXKS2`，QEMU 9.2.4（`/root/s5m2-v37/work/qemu-s5m2/build/qemu-system-aarch64`）
- 最终运行：`/root/s5m2-v37/work/track-a/final/run8`，三模式 `main` / `nosdlut` / `restock` 全部退出码 `0`
- 结论：**在“原厂 RTOS 上下文中的 RAM 调试入口”下，完整轨 A（`BULB.TXT → LMOD → LUMEN.LMD → SDLUT.LMD`）加载、菜单交互、合法 CUBE 启用/切换、损坏 CUBE 拒绝、禁用恢复、缺 SDLUT 核心正常、以及冷重启原厂恢复均通过实测。** 该入口**不是 Service Mode op `0x66`**，也不是 host/baremetal mock；但也不是真机/物理卡验证，且 QEMU ISP 管线不支持真实图像处理，本报告只证明插件活跃缓冲、内部参数、OEM GS live 视图与 UI 状态，**不宣称真实 ISP 成像或模拟色条为真实 ISP 图像**。

## 1. 入口边界与覆盖范围（必读）

| 项目 | 说明 |
|---|---|
| 上游事实 | `/root/s5m2-v37/emulator` 没有 Service Mode、USB op `0x66` 或 `BULB.TXT` Stage-1 cave loader；项目 `mods/verify_qemu.py coldboot` 的 L3 回归依赖修改 NAND 的 L1 加载器，属于明确禁止路径，**未使用**。 |
| 本次完整轨 A 入口 | 原厂 `--camera-ui --display none --boot-from-nand --nand-raw <一次性副本> --sd-image <虚拟卡>` 启动；通过原厂 UI 完整首设置并进入回放激活 SD DFS 挂载；在原厂 TSK4302 输入分发点 `0x11D0ABA10` 用 GDB 设置寄存器，在任务上下文执行 RAM 内 `BULB.TXT`（VA `0x1C4400000`/PA `0x4C4400000`），由原厂 LMOD 加载 LUMEN，再由 Lumen 按 `LIST.TXT` 加载 SDLUT/FLSHFST/SHUTTER；后续通过真实按键序列操作原厂 Fn 选择器与 Lumen UI。准确标记为**原厂 RTOS 上下文中的 RAM 调试入口**，不冒充 Service Mode op `0x66`。 |
| 与“仅桥接/插件测试”的区别 | 仅桥接/插件测试（host/baremetal mock 或直接调用 `bulb_bridge`/`sd_lut` 函数并伪造 DFS/UI 返回值）不能证明固件加载、SD 卡读取、原厂菜单绑定与重启行为；本报告门禁 G4–G8 全部在同一次 QEMU 原厂系统启动中，经过原厂 RTOS 任务、SD/DFS、LMOD、Lumen UI 和 SDLUT，状态全部从 live RAM / GDB / 原厂 OSD / 屏幕截图读取，不以 host mock 替代整机结论。 |
| 禁止项遵守 | 未上真机、未接触物理 SD 卡、未写 NAND（NAND 一次性副本前后 SHA-256 不变）、未修改签名验证、未操作/披露密钥、未研究或绕过任何密码学保护、未转派/上传本地内容；禁止直接篡改测试断言或伪造内存成功。 |
| ISP 限制 | QEMU 仿真 ISP 不支持真实图像处理，因此没有生成或验证真实 ISP 成像；`G6` 的“生效”证据是 `sd_lut` 内部 `active/generation`、layer0 729 节点 RGB 缓冲内容、OEM GS live 视图以及 UI 开关/提示，已明确标注“非真实 ISP 图像”。 |

## 2. 源输入摘要、虚拟卡与构建产物

### 2.1 原厂 NAND 与输入哈希（归档见 `inputs/`）

| 输入 | SHA-256 / 说明 |
|---|---|
| `/root/s5m2-v37/work/review/stock.raw` | `55be4be485cb899425c04c7a834eaaec0c33982166137d545f0d4a5c0ca241fb`（276,824,064 B，只读原件） |
| `card2.initial.raw`（完整轨 A 虚拟卡） | `84835e87705202c233de39342205fda177531a5989e6e09f7e0ddf0e12b46241`（4 GiB FAT32，卷标 LUMIX） |
| `variants/card_nosdlut.raw` | `972425e2e9f3f3669bf96d20b48bf06ec91a655710a53fe4988bebe75217cde9`（删除 `LUMIX/MODS/SDLUT.LMD` 目录项，其余文件不变） |
| `work/build/sd_photo_pack/BULB.TXT` | 4,106 B，`18b05f26e13aafbb9d43a9df98f8409f998b8fcc41fc444a63ac101d30565fb6` |
| `LUMIX/LUMEN.LMD` | 93,032 B，`ee493ca6e3f573312a179e961cb2d5f74a0e9be637c303fddc8a140c3c8a032d` |
| `LUMIX/MODS/SDLUT.LMD` | 12,088 B，`60f6e8d65cdc2a4ba44b6e8f7180ca933b9e16d2dd2f54e81429841f74680522` |
| `LUMIX/MODS/FLSHFST.LMD` | 14,648 B，`d4f21553d74a6f9dee392e089267231cc5d10aff5a94e461ef94e1086184038f` |
| `LUMIX/MODS/SHUTTER.LMD` | 6,528 B，`d6d3a59ec775b682e412ed9160b59d72241067f19b6bf9f2c4336921f798adab` |
| `LUMIX/MODS/SDCACHE.LMD` | 11,476 B，`e8e118669091299051115b348706e12f03b0af6d0f30c521f6ce3cd4b1c15285`（注意：`card2.initial.raw` 的 7z 列表**没有** SDCACHE.LMD；`LIST.TXT` 仍列出该名，Core ledger 记其 `status=7 disabled`） |
| `LUMIX/MODS/LIST.TXT` | 48 B，`7cd68a3e9593edd1cf9ae1e596a196d1d9d89a950ba576e6d5ef91d92f25eb78` |

完整哈希列表：`inputs/source_sha256.txt`；LMOD 头解析：`inputs/lmod_headers.json`；虚拟卡目录列表：`inputs/card2_7z_list.txt`、`inputs/card_nosdlut_7z_list.txt`。

### 2.2 虚拟卡目录

`card2.initial.raw`（完整轨 A，10 文件 5 目录）：

```
BULB.TXT
DCIM/100_PANA/P1000001.JPG
LUMIX/LUMEN.LMD
LUMIX/MODS/LIST.TXT
LUMIX/MODS/FLSHFST.LMD
LUMIX/MODS/SHUTTER.LMD
LUMIX/MODS/SDLUT.LMD
LUTS/IDENT.CUBE
LUTS/SWAPRB.CUBE
LUTS/BROKEN.CUBE
```

`variants/card_nosdlut.raw`：同上文件列表，但 `LUMIX/MODS/SDLUT.LMD` 已通过 `make_card_nosdlut.py` 将 FAT32 LFN/8.3 目录项置 `0xE5` 删除（`7z l` 列表共 9 文件，无 SDLUT.LMD）。

### 2.3 构建产物与 ABI（`inputs/lmod_headers.json`）

- `BULB.TXT` 构建：clang `--target=aarch64-none-elf -march=armv8-a+nofp+nosimd -mgeneral-regs-only -mstrict-align -mno-outline-atomics -Os`，`ld.lld` + `bulb_bridge.ld`，`objcopy` raw；已做无 FP/SIMD/原子指令审计。BULB 是进入原厂 RAM 调试入口的代码文本，不是 NAND 加载器补丁。
- **LMOD 头格式**：little-endian 64 B，`<4sHHIIQIIII16sQ`（magic `"LMOD"`、ABI、flags、target_fw、min_api、load_va、entry_off、code_size、bss_size、crc32、name、reserved/reloc_count）。
- `LUMEN.LMD`：ABI **1**，flags=1，target_fw=`0x0374`，min_api=1，load_va=`0x102a00000`，entry_off=`0x133c`，code_size=92,968，bss=4,792，crc32=`0x5ff5125d`，**实际入口 VA `0x102A0133C`**。
- `SDLUT.LMD`：ABI **2**（relocatable，relocs=40），flags=5，target_fw=`0x0374`，load_va=0（动态分配），entry_off=0，code_size=11,864，bss=3,536，crc32=`0xb001c046`；主路径实际加载 `load_va=0x102a60000`，**实际入口 VA `0x102A60000`**。
- `FLSHFST.LMD`：ABI **2**（relocs=118），target_fw=`0x0374`，entry_off=`0x360`，code_size=14,112，bss=408，crc32=`0xa33a167e`；主路径 `load_va=0x102a64000` → 实际入口 `0x102A64360`（nosdlut 中 SDLUT 缺位后复用 `0x102a60000` → 实际入口 `0x102A60360`）。
- `SHUTTER.LMD`：ABI **2**（relocs=14），target_fw=`0x0374`，entry_off=0，code_size=6,408，bss=3,648，crc32=`0x1eca1684`；主路径 `load_va=0x102a68000` → 实际入口 `0x102A68000`（nosdlut 中 `0x102a64000` → `0x102A64000`）。
- `SDCACHE.LMD`：ABI **2**，relocs=13，code_size=11,360，crc32=`0xf0a6e6a9`；两模式 ledger 均 `status=7`（disabled，`load_va=0`）。

测试 CUBE 文件（`evidence/track-a/artifacts/cubes/`，由 `make_test_cubes.py` 生成后放入虚拟卡）：

| 文件 | 大小 | SHA-256 | 内容 |
|---|---:|---|---|
| `IDENT.CUBE` | 20,520 B | `809fe0b10cd10a6bbfc22f27fb1d6264138794943311b97a56e9214589ea959a` | 合法 9×9×9 CUBE，标题 `Identity Test`，729 节点恒等映射 |
| `SWAPRB.CUBE` | 20,523 B | `d4dc05a513672254b1f385c996e297455eba774a948c3b86a0777c688fb1c78f` | 合法 9×9×9 CUBE，标题 `Channel Swap RB`，每节点 R/B 交换 |
| `BROKEN.CUBE` | 10,259 B | `3331d67d436393cf03d1c0d6ffa6a9b232fcc96af756b7d84cf5f48af2bddc28` | 截断/损坏 cube（不足 729 节点），用于拒绝测试 |

## 3. 门禁结果矩阵（run8）

| 门禁 | 场景 | 结果 | 关键证据 |
|---|---|---|---|
| G1 | 原厂系统首设置后待机 OSD | **PASS** | main/restock `G1-stock-standby.png`；OSD `['0x0','0x0','0x1001',...]` |
| （入口激活） | 进入原厂回放 `photo_playing` 返回待机以激活 SD DFS | **PASS** | `driver.log` “prime playback/photo playing”；后续任务上下文调用 LMOD 成功；未进入回放时此前已见 idle 超时，故本入口明确包含 priming 步骤 |
| G4 | RAM 内 `BULB.TXT` 在 TSK4302 上下文执行，LMOD 加载 LUMEN | **PASS** | 断点 `0x11D0ABA10` thread `04`；LMOD `magic=0x5453444c, ver=3, done=1, busy=0, calls=1, attempts=1, last_rc=0, loaded_count=1, mod_tag=0x454d554c, load_size=92968, log="ok", last_mount_rc=0, active_drive=0, probe_rc=0`；slot4 首 64B `fd7bbea9...`；parked PC `0x1c4410004`；G 寄存器恢复 `restored_match=true`；返回待机 OSD `0x1001`；`G4-post-restore-standby.png` |
| G5 | 原厂 Fn 选择器选到 `DISP. Lumen` 并绑定、打开 Lumen 菜单与 SDLUT 子页 | **PASS** | 78 次确认单步、`fn_misses=0`；光标 `pg=40,row=65,fn=0x130,col=2`，raw `28413001000000000000020000000000`；EEPROM `0x40F81FB5A=0x0130`，live `0x41609256E=0x0130`；Lumen UI `magic=0x49553553, ver=2, open=1, page_count=3, hud_count=2`；Shoot 页有 `SD Unlimited LUT` 行；子页 `subpage=17,parent_row=1,opt=[0,0,17,1,0,0,0,0]`；截图 `G5-fn-lumen-highlighted.png`, `G5-lumen-menu-open.png`, `G5-lumen-shoot-tab.png`, `G5-lumen-shoot-row-sdlut.png`, `G5-sdlut-page.png` |
| G6a | 选择 `#1 IDENT~1.CUB` 并启用 | **PASS** | `active=1, generation=1, error_code=0, file_idx=0, title="Identity Test"`；layer0 `valid=1, grid_n=9, rgb_bytes=4374, crc=0x683ccc6d, sha256=816d065e...8837`，与对 `IDENT.CUBE` 源文件独立解析计算完全一致；`stock_sel=[1,2,0,0,41,41,100,100]`，`live_sel=[1,2,1,0,2,41,100,100]`，OEM GS live 视图相同（SHA `743ed0ae...`）；`G6-sdlut-row6-ident.png`、`G6-ident-active.png` |
| G6b | 切换到 `#2 SWAPRB~1.CUB` | **PASS** | `active=1, generation=2, error_code=0, file_idx=1, title="Channel Swap RB", crc=0x6f6cb756, sha256=afaf2846...d749`，与源文件解析一致；全 729 节点严格 `(R2,G2,B2)==(B,G,R)`，`mismatch=0/729`；OEM GS live 视图保持 `[1,2,1,0,2,41,100,100]`；`G6-sdlut-row7-swaprb.png`、`G6-swaprb-active.png` |
| G6c | 选择 `#3 BROKEN~1.CUB`（损坏 cube）被拒绝，保持当前 LUT | **PASS** | `active=1, generation=2（不变）, error_code=3, ui_notice=2`；layer0 仍 `file_idx=1, title="Channel Swap RB", crc=0x6f6cb756, sha256=afaf...d749`；OEM GS live 视图不变；截图 `G6-sdlut-row8-broken.png`、`G6-broken-rejected.png` 显示 `Action failed. Check SD card` |
| G6d | 回 row0 执行 SET 禁用，恢复 Stock | **PASS** | `active=0, generation=3`；`stock_sel=[1,2,0,0,41,41,100,100]`；按 `sl_revert_stock()` 源码语义核对 OEM GS live 视图恢复为 `[1,2,0,0,41,41,100,100]`（`g_st.live_sel` 结构体保持旧值 `[1,2,1,0,2,41,100,100]`，脚本已按源码改为核对 OEM live 视图）；toggle OFF；`G6-sdlut-row0-status-active.png`（ON + row0 选中）、`G6-disabled-stock.png`（OFF）、`G6-disabled-standby.png` |
| G7 | 缺失 `LUMIX/MODS/SDLUT.LMD` 时 Lumen 核心正常 | **PASS** | LMOD `last_rc=0, done=1, loaded_count=1, mod_tag=0x454d554c`；Core ledger `listed_count=4, loaded_count=2, failed_count=1`：`SDLUT.LMD status=1 load_va=0 code_size=0`（失败），`FLSHFST`/`SHUTTER` `status=0 init_rc=0`，`SDCACHE status=7`；ledger 日志只有 `plugin ok`×2，无 `sdlut ready`；Lumen UI `magic=0x49553553 open=1, page_count=2, hud_count=1`（对比 main 为 3/2）；Shoot 页可见 `SD plugins 2/4`，**无** `SD Unlimited LUT` 行，列表交互 `row 0→1→0`、`frames [8,10,12]`；截图 `G7-nosdlut-lumen-shoot.png`、`G7-nosdlut-after-close.png`；QEMU `rc=0`、NAND 不变 |
| G8 | 退出/冷重启恢复原厂（全新一次性副本） | **PASS** | `restock` 冷启动：UI magic 前为 `0x0`（非 `0x49553553`）；原厂 Q.MENU OSD `0x115d`；OEM Image Quality 菜单 OSD `0x10ed`；截图 `G8-restock-qmenu.png`、`G8-restock-oem-menu.png`、`G8-restock-standby.png`；`qemu_rc=0`；NAND/卡 SHA-256 前后不变 |
| G9 | 每轮退出与 NAND/硬件检查 | **PASS** | 三模式 `main.rc=nosdlut.rc=restock.rc=0`；每轮 `qemu_rc=0`；运行结束 `pgrep qemu-system` 无残留；每轮 NAND 输出哈希均为 `55be4be...241fb`（`unchanged=true`）；`stock.raw` 在 start/after-main/after-nosdlut/after-restock 均为 `55be4be...241fb`（`stock.sha256.log`）；主路径虚拟卡因原厂首设置/Fn 绑定/KV 发生预期非 NAND 更改（`84835e... → 568ae43c...`），nosdlut 卡同样发生首设置/Fn 绑定更改（`972425... → 6873108e...`），restock 卡前后不变（`84835e...`） |
| G10 | 范围与限制声明 | **如实记录** | 仅“原厂 RTOS 上下文 RAM 调试入口”，非 Service Mode op `0x66`；host/baremetal mock 不算整机端到端；QEMU ISP 不支持真实图像，未以模拟色条冒充 ISP 输出；未做真机/物理卡验证 |

## 4. 菜单与启用/禁用可视化核对

已人工查看 run8 归档截图确认：

- `main/G5-fn-lumen-highlighted.png`：Fn 选择器高亮 `DISP. Lumen`。
- `main/G5-lumen-menu-open.png`：Lumen 四分类菜单正常打开。
- `main/G5-lumen-shoot-tab.png`：Shoot 页 `SD plugins 3/4` 且存在 `SD Unlimited LUT` 行。
- `main/G5-sdlut-page.png`：SDL Unlimited LUT 子页初始 OFF/Stock。
- `main/G6-sdlut-row6-ident.png`、`G6-sdlut-row7-swaprb.png`、`G6-sdlut-row8-broken.png`：分别选中 `#1 IDENT~1.CUB`、`#2 SWAPRB~1.CUB`、`#3 BROKEN~1.CUB`（行高亮与文件名一致）。
- `main/G6-broken-rejected.png`：损坏 cube 显示 `Action failed. Check SD card`。
- `main/G6-sdlut-row0-status-active.png`：toggle ON、`SD Direct LUT` 状态行选中；`main/G6-disabled-stock.png`：toggle OFF、恢复 Stock；`main/G6-disabled-standby.png`：关闭回待机。
- `nosdlut/G7-nosdlut-lumen-shoot.png`：Shoot 页 `SD plugins 2/4`，无 `SD Unlimited LUT` 行；`G7-nosdlut-after-close.png`：返回待机。
- `restock/G8-restock-qmenu.png`、`G8-restock-oem-menu.png`：原厂 Q.MENU 与 `Image Quality 1` 原厂菜单；`G8-restock-standby.png`：待机。

所有截图位于 `evidence/track-a/final/run8/{main,nosdlut,restock}/`。

## 5. 实际模块入口与 SD 读取说明

- **实际执行入口**：LUMEN 入口 `0x102A0133C`（header load_va `0x102a00000` + entry_off `0x133c`）；主路径 SDLUT 动态加载到 `0x102a60000`，entry_off=0 → `0x102A60000`；FLSHFST `0x102A64360`；SHUTTER `0x102A68000`；缺 SDLUT 路径 SDLUT `status=1` 未加载，FLSHFST 复用 `0x102a60000`（入口 `0x102A60360`）、SHUTTER 加载到 `0x102a64000`。
- **SD 读取证据**：虚拟卡经原厂回放 priming 激活 DFS 挂载（LMOD `last_mount_rc=0, active_drive=0, probe_rc=0`）；Lumen 通过 `LIST.TXT` 加载插件；SDLUT 列表返回 3 个文件，选中后 `title/file_idx` 正确、layer0 的 4,374 字节 RGB 缓冲（729 节点×3×u16 LE）SHA-256 与 CRC32 与从虚拟卡上对应 `.CUBE` 源文件独立解析计算的结果**逐字节一致**（IDENT `816d065e...`/`0x683ccc6d`；SWAPRB `afaf2846...`/`0x6f6cb756`；并且 729/729 节点满足 R/B 置换），证明实际读到并解析了该 SD 文件而非内存预设值。QEMU 未提供独立块层读计数，因此不以未采集的块计数作额外声称。
- **内部参数对照**：`stock_sel=[1,2,0,0,41,41,100,100]` 与 `live_sel` 在启用 IDENT/SWAPRB 时变为 `[1,2,1,0,2,41,100,100]`，OEM GS live 视图同步；BROKEN 拒绝与禁用时按上述门禁变化；`generation` 仅在成功加载（1→2）与禁用（2→3）递增，BROKEN 保持 2。未修改任何签名验证或保护逻辑。

## 6. 失败重试与调试记录（透明披露）

- run3：Fn 列表陈旧读导致跳项错过 `0x0130`；驱动改为等待光标变化；QEMU 正常退出、NAND 未变。
- run4：`sdlut_goto_row` 仅等内部 row 变化即返回，截图落后一帧且 `ret` 过早导致禁用 SET 被丢；驱动增加渲染 settle 与 UI `active==0` 轮询；不是固件/插件失败。
- run5：Fn/列表按键保留 0.10s 导致方向键在按住期间重复跳项；改为确认固件采样后立即释放。
- run6：`restock` 单次 `tab` 未被采样；所有非去抖键改用采样确认。
- run7：Fn 长按打开偶发失败；改为采样确认 + 按住期间监测 OSD `0x4011` 后释放。
- run8：统一脚本三模式全部 `rc=0` 通过；以上均为**测试驱动输入注入时序**问题，与产品功能无关，未修改产品源码或伪造状态。
- 早先 run1 的禁用断言曾错误要求 `g_st.live_sel` 结构体等于 Stock，核实 `sl_revert_stock()` 源码后改为核对 OEM GS live 视图；这是修正错误测试断言而非放宽正确断言。

## 7. 交付物清单

- 本报告：`evidence/track-a/REPORT.md`
- 计划与边界：`evidence/track-a/PLAN.md`
- 最终状态：`evidence/track-a/status.txt`
- 门禁矩阵：`evidence/track-a/MATRIX.md`
- 独立验证脚本：`evidence/track-a/scripts/`（最终驱动 `run_track_a_full.py`、编排 `run_track_a_all.sh`、`make_card_nosdlut.py`、`make_test_cubes.py`、`parse_ledger.py` 等）
- 命令说明：`evidence/track-a/final/run8/COMMANDS.md`
- 输入摘要：`evidence/track-a/inputs/`（`source_sha256.txt`、`lmod_headers.json`、虚拟卡 7z 列表）
- 最终日志/截图/JSON/小型二进制：`evidence/track-a/final/run8/{main,nosdlut,restock}/`
  - `driver.log`、`qemu.log`、`uart.log`、`result.json`、`sdlut_*.json`、`ledger_parsed.json`
  - `ledger_after.bin`、`slot4_after.bin`、`rgb_*_layer0.bin`、`oem_*.bin`、`fn_*.bin`
  - 全部 `G*.png` 截图；根目录 `stock.sha256.log`、各模式 `*.rc`、`*.stdout`、`inputs-*.sha256`
- 补丁记录：`evidence/track-a/patches/harness_changes.md`、`evidence/track-a/patches/capstone4_sitecustomize.py`
- 说明：未复制 4 GiB 虚拟卡、一次性 NAND 副本、`.ppm` 原始帧、16 MiB `slab_*.bin` 等大体积中间文件；其路径与哈希在 `driver.log`/`result.json`/`inputs-*.sha256` 中保留。早期探索截图/日志仍在 `evidence/track-a/screenshots/` 与 `evidence/track-a/logs/`（最终以 `final/run8` 为准）。