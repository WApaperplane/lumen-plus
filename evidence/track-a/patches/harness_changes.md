# 补丁与独立适配记录

## 原则与范围

- **未修改任何共享产品源码**：`E:\S5M2\lumen-plus` 下的 `mods/`、`tools/` 以及模拟器 `/root/s5m2-v37` 的源码均未改动。
- 所有改动仅位于独立验证脚本目录 `evidence/track-a/scripts/` 与 WSL 独立兼容目录 `/root/s5m2-v37/work/track-a-compat/`。
- 未修改签名验证、未操作或披露密钥、未写 NAND、未研究或绕过密码学保护。
- 所有失败门禁断言均依据真实 RAM 读取结果；未伪造内存、未跳过门禁。唯一一次断言修正（禁用后核对 OEM GS live 视图而非 `g_st.live_sel` 结构体）依据 `mods/plugins/sd_lut/sd_lut.c` 的 `sl_revert_stock()` 实际语义，并已在 REPORT 的调试记录中披露。

## 补丁/适配 1：Capstone 4.0.2 兼容哨兵（预先存在）

- 文件：`evidence/track-a/patches/capstone4_sitecustomize.py`
- WSL 镜像：`/root/s5m2-v37/work/track-a-compat/sitecustomize.py`
- 用途：Capstone 4.0.2 未导出 `ARM64_GRP_LSE` 时提供哨兵常量，避免分析脚本导入失败；不改变模拟器或固件行为。通过 `PYTHONPATH=/root/s5m2-v37/work/track-a-compat` 在独立进程生效。

## 补丁/适配 2：测试驱动输入注入时序（仅 `run_track_a_full.py`）

最终版本包含以下本地驱动修改（均不改变固件/插件，不伪造状态）：

1. **Fn/列表方向键采样确认**：`tap_sampled()` 先发送 QMP `input-send-event` 按下，轮询固件 Key-State 寄存器 `0x416D240F0` 确认识别到按下后立即释放，并等到恢复基线；避免 TCG 负载下短按丢键、长按重复或陈旧读导致的跳项。方向键长按会在固件侧重复，因此确认采样后不额外保持按住。
2. **光标变化确认**：Fn 选择器与 SDLUT 列表导航在按键后等待光标字段（`pg/row/fn/col` 或 `row/subpage/pane/tab`）真实变化，再额外等待渲染稳定（Fn 800ms / 列表 750ms），防止截图落后一帧以及下一次按键赶在上一键释放前发出。
3. **Fn 打开长按确认**：打开原厂 Fn 选择器时先确认 `tab` 按下被固件采样，按住并在按住期间轮询 OSD `0x4011`（最多 4.5s），释放后核对 OSD 仍为 `0x4011`；未打开则重试，避免盲按固定 3.0s 偶发丢键。
4. **禁用 SET 重试**：在 SDLUT row0 通过 `ret` 执行 SET 后，通过 UI 状态轮询 `active==0`（允许输入采样重试），不直接写内存或状态变量；截图在状态稳定后采集。
5. **退出与日志收尾**：`Session.close()` 在关闭日志文件前记录输出 NAND/卡哈希与 QEMU 返回码，保证每轮清理及哈希记录完整。

## 崩溃/失败重试记录（测试驱动时序，不是产品功能失败）

- run3/run4/run5/run6/run7 中出现过 Fn 列表跳项、`ret` 过早、单次 `tab` 丢键等输入注入时序问题；对应轮次 QEMU 均 `rc=0` 正常退出且 NAND 不变。最终脚本按上述采样/确认逻辑修复后，run8 三模式全部 `rc=0` 通过。相关失败仅作为调试过程记录，不计入整机功能失败或门禁通过。
- `run2` 曾因驱动 `finally` 在关闭日志后调用 `s.log` 导致退出码 1；修复为 `close()` 内先写输出哈希再关日志，run8 无此问题。