# `AFPRO.LMD` · 拍照精准对焦与小光圈真相位插件

将 `doubleloves/lumix-s5m2x-research` 已真机验证的 660 B 四模块精准对焦栈安全移植至 Lumen 插件体系，严格零盲写。

## 四大独立模块（Lumen → 拍摄 → 精准对焦 (AF Pro)）
1. **小光圈相位门 (`PDAF-F18`)**：将原厂 F8.0 强制退回 DFD 反差对焦的门限放宽至 **F11 / F14 / F18**（支持无 CFG 时的只读唯一特征扫描 `hits == 1`）。
2. **质心防抖死区 (`CellHyst`, 112 B)**：在 13×5 选格质心半格边界增加 ±0.15 格迟滞，抑制对焦点左右横跳。
3. **窄主体追焦锁 (`MovLock`, 260 B)**：修复移动窄主体因 3 帧旧点落出当前框被误清分卡死旧槽的缺陷。
4. **选槽迟滞防跳 (`SlotHyst`, 284 B)**：在下游选槽边界增加 ±8 AF 单位死区，消除每两帧翻槽。

## S5M2 V3.7 离线标定（零盲写护栏）
使用本机导出的 S5M2 V3.7 `rtdump.bin` 或 `06_compress_pr_raw.bin` 运行：
```bash
python3 mods/plugins/af_pro/port_v27_to_v37.py --bin rtdump.bin --base 0x11CA36000 --out E:/LUMIX/AFPRO.CFG
```
仅当特征严格唯一命中（`hits == 1`）且机内 DRAM 原指令完全一致时才会允许开启；关闭或关机自动逐字回滚并清零代码洞。
