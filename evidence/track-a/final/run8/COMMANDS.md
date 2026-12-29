# Track A — 最终可复现命令（run8）

所有命令均在 WSL `NXKS2` 中执行；项目位于 `/mnt/e/S5M2/lumen-plus`（Windows `E:\S5M2\lumen-plus`）。未使用真机、物理 SD 卡，未写 NAND，未修改签名验证或密钥。

## 1. 环境与输入确认

```bash
# 原厂 NAND 一次性副本来源（只读校验，不作为 --nand 直接传入）
sha256sum /root/s5m2-v37/work/review/stock.raw
# 55be4be485cb899425c04c7a834eaaec0c33982166137d545f0d4a5c0ca241fb

# 虚拟卡源快照（含 BULB.TXT / LUMIX / LUTS / DCIM）
sha256sum /root/s5m2-v37/work/track-a/card2.initial.raw
# 84835e87705202c233de39342205fda177531a5989e6e09f7e0ddf0e12b46241
7z l /root/s5m2-v37/work/track-a/card2.initial.raw

# 缺 SDLUT 变体（FAT32 目录项置 0xE5，无 SDLUT.LMD）
sha256sum /root/s5m2-v37/work/track-a/variants/card_nosdlut.raw
# 972425e2e9f3f3669bf96d20b48bf06ec91a655710a53fe4988bebe75217cde9
7z l /root/s5m2-v37/work/track-a/variants/card_nosdlut.raw

# 输入与 LMOD 头摘要（已归档）
# evidence/track-a/inputs/source_sha256.txt
# evidence/track-a/inputs/lmod_headers.json
# evidence/track-a/inputs/card2_7z_list.txt
# evidence/track-a/inputs/card_nosdlut_7z_list.txt
```

## 2. 最终三模式整机 RAM 验证（run8）

```bash
bash /mnt/e/S5M2/lumen-plus/evidence/track-a/scripts/run_track_a_all.sh \
  /root/s5m2-v37/work/track-a/final/run8 "main nosdlut restock"
```

该脚本对每个模式：

1. 调用 `check_stock.sh` 校验 `/root/s5m2-v37/work/review/stock.raw` SHA-256；
2. 用 `cp --sparse=auto` 从 `stock.raw` 复制一次性 `nand-<mode>.raw`，从对应虚拟卡快照复制一次性 `card-<mode>.raw`；
3. 记录输入 SHA-256；
4. 运行 `run_track_a_full.py --mode <mode> --out ... --nand ... --card ...`；
5. 记录模式返回码，确认无残留 `qemu-system-aarch64`，并再次校验原厂 `stock.raw`。

每个模式的 QEMU 实际入口命令（由 driver.log 记录，示例为 main；nosdlut/restock 仅路径不同）：

```bash
/root/s5m2-v37/emulator/run.sh --camera-ui --display none --boot-from-nand \
  --nand-raw /root/s5m2-v37/work/track-a/final/run8/nand-main.raw \
  --sd-image /root/s5m2-v37/work/track-a/final/run8/card-main.raw \
  --qemu-args -monitor none \
  -qmp unix:/root/s5m2-v37/work/track-a/final/run8/main/qmp.sock,server=on,wait=off \
  -gdb unix:/root/s5m2-v37/work/track-a/final/run8/main/gdb.sock,server=on,wait=off
```

驱动环境由运行入口设置/记录为：`S5M2_ALLOW_CUSTOM_BLOCK=1`、`S5M2_TIMEOUT=0`、`S5M2_RTOS_DELAY_MS=1500`、`S5M2_LOG=<out>/uart.log`；QEMU 版本为 9.2.4（`/root/s5m2-v37/work/qemu-s5m2/build/qemu-system-aarch64`）。

阶段流程（`run_track_a_full.py`）：
- 原厂完整首设置 → 待机 OSD `0x1001`；
- 进入原厂回放并等到 `photo_playing`，返回待机以激活原厂 SD DFS 挂载；
- GDB 断点 `0x11D0ABA10`（TSK4302 输入分发点）命中后，将 `BULB.TXT` 写入 RAM（VA `0x1C4400000` / PA `0x4C4400000`），设置寄存器在任务上下文执行，核对 LMOD/Lumen 加载；
- 按 `tab` 长按打开原厂 Fn 选择器（OSD `0x4011`），逐项确认光标移动到 `DISP. Lumen`（fn id `0x0130`），`ret` 绑定；
- 打开 Lumen 菜单、Shoot 页、SD Unlimited LUT 子页；
- 按顺序选择 `#1 IDENT~1.CUB`、`#2 SWAPRB~1.CUB`、`#3 BROKEN~1.CUB`，再回 row0 执行 SET 恢复 Stock；
- 关闭 Lumen 回待机，优雅 `quit` QEMU，校验进程退出与 NAND/卡 SHA-256；
- `nosdlut` 使用删除 SDLUT.LMD 后的虚拟卡重复加载、绑定与 Lumen 菜单/列表交互；
- `restock` 使用全新一次性 NAND/虚拟卡冷启动原厂系统，检查 UI magic、原厂 Q.MENU（`0x115d`）与 OEM 菜单（`0x10ed`）。

## 3. 证据解析与校验

```bash
# 每模式模块账本（RAM ledger）解析
python3 /mnt/e/S5M2/lumen-plus/evidence/track-a/scripts/parse_ledger.py \
  /root/s5m2-v37/work/track-a/final/run8/main/ledger_after.bin
python3 /mnt/e/S5M2/lumen-plus/evidence/track-a/scripts/parse_ledger.py \
  /root/s5m2-v37/work/track-a/final/run8/nosdlut/ledger_after.bin

# 从 CUBE 源文件独立计算 9x9x9=729 节点、每节点 3xLE u16 的 RGB 字节摘要
# 结果：
#   IDENT : rgb_bytes=4374 sha256=816d065ed20008c2923be4952d03d978011d7679fd4a3159dbb61f7bd1758837 crc32=0x683ccc6d
#   SWAPRB: rgb_bytes=4374 sha256=afaf284692066687245a16c52de5bfd33f925d6572afa1971d91848f3c58d749 crc32=0x6f6cb756
# 与 g_st/layer0 内存读回的摘要一致。

# 测试 cube 生成与损坏 cube 设计
python3 /mnt/e/S5M2/lumen-plus/evidence/track-a/scripts/make_test_cubes.py
# 注意：CUBE 源文件已固定在 evidence/track-a/artifacts/cubes/ 并放入虚拟卡；
# 再次运行生成脚本仅用于复现生成方式，不需覆盖已有测试输入。
```

## 4. 兼容性补丁环境

```bash
# Capstone 4.0.2 兼容哨兵（仅在独立目录，不改共享源码）
PYTHONPATH=/root/s5m2-v37/work/track-a-compat python3 -m py_compile \
  /mnt/e/S5M2/lumen-plus/evidence/track-a/scripts/run_track_a_full.py
```

最终 run8 结果：`main.rc=0`、`nosdlut.rc=0`、`restock.rc=0`，三模式 `qemu_rc=0`，运行结束时无残留 `qemu-system-aarch64`，原厂 `stock.raw` SHA-256 在运行前、main 后、nosdlut 后、restock 后均为 `55be4be...241fb`（详见 `stock.sha256.log`）。