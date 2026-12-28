# Lumen-Plus 融合架构定案与开发路线图（S5M2 FW V3.7 · 拍照优先版）

以 `catf1shi/lumen`（L1/L2/L3 热加载架构、Core ABI v11、原生 OpenVG/FDL 四分类菜单、QEMU 全链路仿真）作为唯一主干底座，结合 `LumiMod`（S5 开源生态 Metol 式无限 SD 直读思想）、`doubleloves/lumix-s5m2x-research` 与 `LoredCast/lightbulb`（含 `s5m2-plus`）的高价值拍照向功能构建独立演进仓库。

---

## 一、 核心定案原则

1. **独立工作区**：主开发目录为 `e:\S5M2\lumen-plus`，保持 `e:\S5M2\repos\*` 与 `e:\S5M2\s5m2-plus` 只读对照。
2. **双轨同构引导（先走轨 A 零刷机 + QEMU 双重验证）**：
   - **轨 A（当前真机主力）**：相机暂不刷入 L1 Flash，开发 Service Mode 纯 RAM 引导桩（`BULB.TXT` 桥接器），在内存中构造与 L1 `sd_loader` 100% 同构的 Tier-2 状态区（`0x102900000`）与 `struct lmod_api`，直接加载运行 SD 卡上的 `/LUMIX/LUMEN.LMD` 与 `/LUMIX/MODS/*.LMD`；拔电池 5 秒即 100% 恢复原厂。
   - **轨 B（远期可选）**：待全套插件长期稳定后，无需改动任何 L2/L3 `.LMD` 二进制，即可无缝切换至标准 L1 `sd_loader` 冷启动底座。
3. **拍照优先 · 视频后置**：全力聚焦 **拍照防卡顿/连拍缓存（`SDCACHE.LMD`）** 与 **Metol 式 SD 卡按需直读无限 LUT（`SDLUT.LMD`）**，其次为 **拍照向小光圈真相位与精准合焦（`AFPRO.LMD`）**；视频录制规格类需求归入远期 Backlog。
4. **GPL-2.0 许可证与代码洁净隔离**：对 `lightbulb` 仅参考硬件地址与机制线索，所有插件均在 `lumen-plus` 体系下按 Freestanding AArch64 C（零 FP/SIMD/LSE、零全局可变 `.bss`、强制 `verify_fingerprints` 与 `Guarded-Setting`）独立实现。

---

## 二、 优先级与模块设计矩阵

| 优先级 | 模块名称 | 核心痛点与架构方案 | 机内入口 |
| :--- | :--- | :--- | :--- |
| **P0** | **`bulb_lumen_bridge` (`BULB.TXT`)** | **轨 A 纯 RAM 免刷机引导桩**：通过 Service Mode 加载至 `0x1_C440_0000`（与 Lumen Tier-2 `0x1_0290_0000..0x1_02C1_FFFF` 零冲突），初始化 `lmod_state`、挂载 `DFS_Mount` Phase-2 重入钩子并当场拉起 `/LUMIX/LUMEN.LMD`。 | 引导层（透明） |
| **P1-A** | **`SDCACHE.LMD`** (+ Core ABI v12) | **拍照防卡顿 & 连拍写回加速**：扩展 Core ABI v12 支持按需向 RTOS SMU 动态直批 **64 / 128 MiB** Normal-WB 大块内存（关闭即归还，不占常规 16 MiB 插件堆）；仅拦截 `\DCIM\...\*.RW2/*.JPG`，64 KiB 块池微秒级吸收连拍，后台低优线程 **1 MiB 连续大块聚合写盘** + Read-After-Write 拍完秒回放 + 满池无缝 Spill-to-SD + `DEINIT_PRE_FLUSH` 关机强制刷空。 | `拍摄` → `连拍 RAM 写缓存` + 取景器 **HUD** (`BUF: N`) |
| **P1-B** | **`SDLUT.LMD`** (Metol 式无限 SD 直读) | **真正的 SD 卡直读 · LUT 数量无限制**：彻底替代现行 `LUTPLUS` 的 `LIST1–8 × 39`（312 上限）、单目录 96 条上限与“整组 ~8.4 MiB 一次性预载入内存”模式：<br>1. **按需单文件流式直读（On-Demand）**：RAM 仅保留轻量分页目录索引 + 当前激活的 1~2 个 33³ RGB 双缓冲（总内存从 ~16 MiB 降至 **< 1 MiB**，把 DRAM 让给连拍）；<br>2. **任意文件夹分类 & 无限数量**：支持 `/LUTS/<任意自定义目录>/` 下存放数千个 `.cube`/`.vlt`，突破 DFS 96 条批次限制，支持机内免重启热刷新；<br>3. **拨轮即点即切 + 全拍照基底格调**：支持 `STD`/`VIV`/`NAT`/`L.ClassicNeo`/`FL`/`PORT`/`L.MonoD` 等全部拍照基底格调、Dual-LUT 双层混合与 0–100% 浓度微调，单文件二进制旁路快取将切 LUT 延迟压至 ~15 ms，取景预览与直出 JPG 一致。 | `拍摄` → `SD 无限 LUT 直读`（支持绑独立 Fn 键秒开切 LUT） |
| **P2** | **`AFPRO.LMD`** | **拍照小光圈真相位 & 抓拍精准合焦**：将 `doubleloves` 真机验证的 `PDAF-F18`（F8→F18 小光圈保持相位对焦不退化 DFD）与 `CellHyst`/`SlotHyst`/`MovLock` 660 B 四模块离线重定位至 S5M2 V3.7，支持分项开关与卸载回滚。 | `拍摄` → `对焦与小光圈相位` |
| **P3** | 视频类与进阶探索 | `GHDR`（单拍多帧计算摄影调研）列为阶段 2 后探索项；`FHD60PD` / `CODECX` / `RAWREC` 等纯视频模块统一后置。 | 暂不排期 |

---

## 三、 执行路线与验证门禁

1. **阶段 0（当前正在执行）**：`e:\S5M2\lumen-plus` 建仓与 Linux WSL 编译/单测全绿 → 配置 QEMU 仿真环境 → 完成轨 A `BULB.TXT` 引导 `LUMEN.LMD` 桥接桩并在 QEMU 与真机跑通现有原生插件（如 `FLSHFST`、`SHUTTER`）。
2. **阶段 1A**：扩展 Core ABI v12 大块 SMU 接口 → 实现 `SDCACHE.LMD` → Host 负例单测 + QEMU 连拍满池 Spill / CRC32 读回 / 关机 Drain 压测 → 轨 A 真机高速连拍实测。
3. **阶段 1B**：实现 `SDLUT.LMD`（游标分页无限扫描 + 按需直读 `.cube`/`.vlt` + `pq_nand_3dlut` 动态对象刷新 + 全拍照基底格调 + 双层浓度）→ 2,000+ 文件目录单测 + QEMU 回归 → 轨 A 真机直出色彩验证。
4. **阶段 2**：完成 S5M2X V2.7 → S5M2 V3.7 对焦锚点特征重定位工具与 `AFPRO.LMD` 插件闭环。
