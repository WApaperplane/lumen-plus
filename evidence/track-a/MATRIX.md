# Track A 结果矩阵（最终 run8）

| ID | 验证点 | 结果 | 核心证据（相对 `evidence/track-a/final/run8/`） |
|---|---|---|---|
| G1 | 原厂待机与基线启动 | PASS | `main/G1-stock-standby.png`、`restock/G1-stock-standby.png`；OSD `0x1001` |
| G4 | 原厂 RTOS 上下文 RAM `BULB.TXT` → LMOD → `LUMEN.LMD` | PASS | `main/result.json` g4：`last_rc=0 done=1 loaded_count=1 mod_tag=0x454d554c load_size=92968`；`main/slot4_after.bin` sha `dfdbf481...`；`main/ledger_parsed.json`；入口 `0x102A0133C` |
| G5 | Fn 绑定 `DISP. Lumen` + Lumen 菜单 + SDLUT 子页 | PASS | `main/result.json` g5：78 步 `fn_misses=0`，fn=`0x130`，EEPROM/live=`0x130`；`main/G5-fn-lumen-highlighted.png`、`G5-lumen-menu-open.png`、`G5-lumen-shoot-tab.png`、`G5-sdlut-page.png` |
| G6a | `IDENT.CUBE` 启用与内部缓冲 | PASS | `main/sdlut_ident.json`、`rgb_ident_layer0.bin`：`active=1 gen=1 err=0`，`sha=816d065e...`、`crc=0x683ccc6d`（与源 cube 解析一致）；`G6-ident-active.png` |
| G6b | 切换 `SWAPRB.CUBE` | PASS | `main/sdlut_swaprb.json`：`active=1 gen=2`，`sha=afaf2846...`、`crc=0x6f6cb756`；729/729 节点 R/B 交换 mismatch=0；OEM live view 同步 |
| G6c | 损坏 `BROKEN.CUBE` 拒绝并保持当前 LUT | PASS | `main/sdlut_broken.json`：`err=3 notice=2 gen=2`，layer0 仍 `SWAPRB` 摘要；`G6-broken-rejected.png` 显示 Action failed |
| G6d | row0 SET 禁用恢复 Stock | PASS | `main/sdlut_disabled.json`：`active=0 gen=3`；OEM GS live 视图恢复 `[1,2,0,0,41,41,100,100]`；`G6-sdlut-row0-status-active.png`（ON）、`G6-disabled-stock.png`（OFF） |
| G7 | 缺 `SDLUT.LMD` 核心正常 | PASS | `nosdlut/ledger_parsed.json`：`listed=4 loaded=2 failed=1`，SDLUT status=1，FLSHFST/SHUTTER status=0；Lumen UI `open=1 page_count=2 hud_count=1`；`G7-nosdlut-lumen-shoot.png` 无 `SD Unlimited LUT` 行且 SD plugins 2/4 |
| G8 | 冷重启恢复原厂 | PASS | `restock/result.json` g8：UI magic `0x0`，Q.MENU `0x115d`，OEM `0x10ed`；`G8-restock-qmenu.png`、`G8-restock-oem-menu.png`、`G8-restock-standby.png` |
| G9 | 退出码 / 无残留 QEMU / NAND 不变 / 原厂 stock.raw 不变 | PASS | `main.rc=nosdlut.rc=restock.rc=0`；三模式 `qemu_rc=0`；`stock.sha256.log` 四次均为 `55be4be...241fb`；各模式 `result.json` `nand_unchanged=true` |
| G10 | 边界/限制 | 如实声明 | RAM 调试入口非 Service Mode op 0x66，非真机/物理卡，非 host mock；不宣称真实 ISP 成像 |

补充说明：
- `nosdlut` 卡、`main` 卡的 SHA-256 运行后变化来自原厂首设置/Fn 绑定/KV 等非 NAND 写入，符合预期；`restock` 卡前后不变。
- 失败/重试轮次（run3–run7）仅由测试驱动输入注入时序导致，未进入最终结果矩阵；详见 `evidence/track-a/patches/harness_changes.md` 与 `REPORT.md` 第 6 节。