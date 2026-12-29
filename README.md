# LUMEN-Plus — 松下 LUMIX S5M2 V3.7 拍照向 Lumen 分支

**简体中文** | [English](README.en.md)

基于 [catf1shi/lumen](https://github.com/catf1shi/lumen) 的 S5M2 V3.7 独立分支，保留 L1/L2/L3 热加载、OpenVG/FDL 机内菜单与 SD A/B KV 架构，重点推进拍照优先能力：SD 卡按需 LUT（`SDLUT`）、连拍 RAM 缓存（`SDCACHE`）、小光圈精准对焦（`AFPRO`），以及免写 NAND 的 Track-A RAM 桥接验证（`BULB.TXT`）。

> [!WARNING]
> 实验性研究仓库，刷写或运行修改版固件存在变砖风险；防砖与 SD 救砖工具尚未在真机完全跑通验证。本仓库不包含松下官方固件、密钥、EEPROM 转储或预编译解密产物。

## 当前进度（2026-12-29）

**Track-A QEMU 整机验证已完成（run8 最终三模式）：**

- 完整路径：`BULB.TXT → LMOD → LUMEN.LMD → SDLUT.LMD`，使用原厂 RTOS 上下文中的 RAM 调试入口（GDB 注入），不写 NAND。
- 三模式 `main / nosdlut / restock` 全部 `rc=0`、`qemu_rc=0`，无残留 QEMU；NAND 一次性副本与原厂 `stock.raw` 的 SHA-256 前后不变。
- 通过门禁：LMOD 加载与返回码、Fn 绑定 `DISP. Lumen`、Lumen 菜单、SDLUT 启用 `IDENT.CUBE`、切换 `SWAPRB.CUBE`、损坏 `BROKEN.CUBE` 拒绝并保持当前 LUT、禁用恢复 Stock、缺 `SDLUT.LMD` 时核心正常、冷重启恢复原厂。
- 覆盖边界：本入口不是 Service Mode op `0x66`，也不是 host/baremetal mock，未上真机或物理卡；QEMU ISP 不支持真实图像处理，仅验证活跃 LUT 缓冲、内部参数、OEM GS live 视图与 UI 状态，**不宣称真实 ISP 成像**。
- 归档证据：[REPORT.md](evidence/track-a/REPORT.md) · [MATRIX.md](evidence/track-a/MATRIX.md) · [run8](evidence/track-a/final/run8/COMMANDS.md) · [REVIEW.md](evidence/track-a/REVIEW.md)

## 模块与状态

| 模块 | 作用 | 当前状态 |
|---|---|---|
| `BULB.TXT` / `mods/bulb_bridge/` | 轨 A 纯 RAM 桥接：构造 Tier-2 状态并拉起 `LUMEN.LMD` | QEMU Track-A 通过；非真机验证 |
| Core `LUMEN.LMD`（Core ABI v12） | L2 运行时：四分类菜单、Fn/我的菜单、Mods、A/B KV、Guarded Setting | Track-A 中加载运行；保留上游插件体系 |
| `SDLUT.LMD` | 按需直读 SD 卡 `\LUTS\` 下 `.cube`/`.cub`（最多 32 目录 / 1,024 文件），原子双缓冲切换，常驻 < 600 KiB | QEMU Track-A 验证启用/切换/拒坏/禁用；真实 ISP 成像未验证 |
| `SDCACHE.LMD` | 64/128 MiB SMU 动态连拍 RAM 缓存、同步聚合写穿、取景器 HUD | 已实现并通过主机单测；QEMU 连拍压测与真机实测待做 |
| `AFPRO.LMD` | 将 S5M2 V3.7 的 PDAF-F18 等 660 B 四模块精准对焦栈移植到插件体系 | 已实现与离线校准工具；真机效果待验证 |
| 上游 Lumen 插件与工具 | `PS_MGR`、`CINEA2`、`LOGC3`（仅源码/脚本）、`LITE60`、`ISPCLEAN`、`FLSHFST`、`SHUTTER`、`DUALFMT` 等 | 见 [mods/README.md](mods/README.md) 与 [docs/README.md](docs/README.md) |

## 目录

- `mods/bulb_bridge/`、`mods/plugins/` — 轨 A 桥接与 L3 插件源码、构建/测试脚本
- `mods/sd_loader/` — L1/L2 核心运行时与共享头文件
- `evidence/track-a/` — 计划、报告、矩阵、驱动脚本、补丁、run8 日志与截图
- `ROADMAP_LUMEN_PLUS.md` — 架构定案、优先级与后续验证门禁
- `s5m2-emulator/`、`tools/`、`docs/` — QEMU 子模块、上游工具链与逆向文档

## 测试与复现

Track-A 驱动与辅助脚本位于 `evidence/track-a/scripts/`，最终命令与产物清单见 `evidence/track-a/final/run8/`。常规单元测试与构建入口见 `AGENTS.md` 及各模块 README；轨 A 使用一次性 NAND 副本与独立虚拟 SD 卡，不接触真机或物理卡。

## 边界

- 本仓库是拍照优先的研究分支，不是稳定发行版；真机使用前应自行完成 QEMU、冷启动与恢复验证。
- Track-A 结果仅覆盖“原厂 RTOS 上下文 RAM 入口 + 虚拟 SD 卡 + QEMU 仿真 ISP 状态”；host/baremetal mock 或模拟色条不算整机端到端，也不代表真实 ISP 成像或画质。
- Track-A 未写 NAND、未改动签名验证或密钥；真机与物理卡验收需另行进行。

## 致谢

基础架构来自 [catf1shi/lumen](https://github.com/catf1shi/lumen)；设计参考 [LumiMod/Luminol](https://github.com/LumiMod/Luminol)、[LoredCast/lightbulb](https://github.com/LoredCast/lightbulb) 与 [doubleloves/lumix-s5m2x-research](https://github.com/doubleloves/lumix-s5m2x-research)。其余上游工具与致谢见原仓库文档。