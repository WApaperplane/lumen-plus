# `SDLUT.LMD` · SD 卡按需直读多目录 3D LUT 插件

面向 S5M2 FW V3.7 的拍照向按需直读 3D LUT 插件，突破原厂 39 槽与整组预载内存瓶颈。

## 当前版本实测能力边界
* **目录与文件容量**：支持 `\LUTS\`（自动回退 `\LUMIX\LUTS\`）下最多 **32 个自定义分类文件夹** 与 **1,024 个 `.cube` / `.cub` 文件**（分页浏览每页 20 条，突破 DFS 单次 96 条上限）。
* **按需单文件直读 + 原子切换**：
  * 开机与切目录仅建轻量文件名索引，**常驻内存 < 600 KiB**（仅保留 Layer 1 / Layer 2 活跃 RGB 槽位）；
  * 切换单个 `.cube` 时瞬时从托管堆申请 2 MiB 文本读取缓冲 + 210 KiB 独立解析暂存区，**全部校验通过后再原子切换，读取完成后立即释放临时缓冲**；损坏或截断的 `.cube` 绝不污染当前活跃 LUT。
* **全拍照基底格调 & Dual-LUT**：支持 `#LUMIXPHOTOSTYLE`（`STD`/`VIV`/`NAT`/`LNEO`/`FLAT`/`PORT`/`LMONO`/`LMONOD`/`LMONOS`/`CNED2`/`CNEV2`/`VLOG`）及机内手动覆盖，支持 Layer 1 / Layer 2 双层叠加与免重启一键重扫 SD 卡。
* **零 EEPROM 污染**：12 处 FW 3.7 点位强制 `verify_fingerprints()` 预检，拔卡/卸载自动恢复原厂状态。
