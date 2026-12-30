# H01 Isaac Lab 单卡实验

实验场景从本地 HumanoidDojo H01 的原生 MuJoCo 运行模型导出。在 Isaac Sim 5.1.0、Isaac Lab 2.3.2 和一张 RTX 5090 上运行 GPU PhysX。每个环境有 43 DOF G1/Dex3、H01 纸箱、餐桌和公寓场景。克隆环境使用物理隔离。

## 本机运行

```bash
cd /home/eai/HumanoidDojo-runtime/isaaclab-h01
python3 run_matrix.py \
    --output matrix-rerun \
    --asset h01_runtime.usdc \
    --reference reference-servo/reference.npz \
    --control servo --window-steps 1500 --gpu 1
```

`run_matrix.py` 默认依次运行 4、8、16、32 路，分别关闭和开启相机。相机使用 640×480 RTX Real-Time `TiledCamera`，在每 100 个物理步后取一批 GPU RGB。每个配置热身 1000 个物理步并计时三个窗口。每个窗口把机器人和纸箱恢复到同一官方初态，其他活动道具保留热身后的状态。回放同一段已录制的 SONIC 电机目标，并按当前 PhysX 关节位置、速度重新计算每个关节的力矩。物理以 500 Hz 推进，SONIC 目标以 50 Hz 更新。计时包含物理和关节反馈，以及开启相机时的渲染和读取。Pi05 推理、SONIC ONNX 推理和训练更新位于计时范围之外。

实验直接复用 `HumanoidDojo-Benchmark/envs/eval-isaac` 的 Python 3.11 与 Isaac Sim。`deps-cu128` 引用本地 Pi05 环境兼容 Blackwell 的 PyTorch 2.7.1+cu128 及其依赖。`deps-lab` 放置 Lab 的额外 Python 依赖，`IsaacLab-2.3.2/source/isaaclab` 提供 Lab 源码。`run_matrix.py` 通过 GPU UUID 设置 CUDA 可见设备，并按物理索引选中对应的 Vulkan 卡。在本机需要通过有权访问 NVIDIA 设备节点的终端运行。

每档的 `kit.log`、`gpu-1.csv`、`result.json` 和 `summary.json` 记录相机状态、GPU 采样、原始计时块及统计值。`matrix.json` 汇总所有档位。显存来自 `nvidia-smi` 的整卡采样。数据同时保留启动峰值和计时窗峰值。

## 官方初态与行为对照

`capture_h01.py` 从官方配置槽位 00 的本机成功记录重建参考轨迹。该轨迹保留 500 Hz 力矩、关节状态与电机目标，覆盖含 2 秒站稳在内的 21.22 秒。`export_h01.py` 使用已应用原生控制配置的 `reference-servo/scene.mjb`、官方 `initial-00.npz` 生成 USD。渲染材质、接触求解、关节限位求解和部分碰撞表示在两个引擎中存在差异。

```bash
python3 run_matrix.py \
    --output parity-rerun \
    --asset h01_runtime.usdc \
    --reference reference-servo/reference.npz \
    --control servo --counts 1 --camera off \
    --warmup-steps 100 --window-steps 100 --windows 1 \
    --parity-steps 10610

/home/eai/HumanoidDojo-Benchmark/envs/eval-isaac/bin/python compare_h01.py \
    --parity parity-rerun/physics-01/parity.npz \
    --reference reference-servo/reference.npz \
    --output parity-rerun/comparison.json
```

行为对照会将其他活动道具一并重置。`--control sonic` 可在单环境行为对照中运行原生 SONIC ONNX 模型，每 10 个物理步读取 PhysX 反馈并解码下一条已记录的 Pi05 动作。`compare_h01.py` 从本机源记录读取原生任务阈值，并报告时间对齐的骨盆、纸箱、关节误差。纸箱高度只能检验抬升条件。官方 H01 还要求双手接触、脱离桌面支撑和持续保持。

已完成的单卡结果为 `matrix-5090-h01/matrix.json`。行为对照分别保存在 `parity-5090-h01/comparison.json` 和 `sonic-parity-5090-h01/comparison.json`。32 路带 RGB 达到约 562 控制步/秒，整卡峰值 9.29 GiB。实时 SONIC 回放在 16.24 秒达到 4 cm 抬升，原生参考为 15.82 秒。两条轨迹在回放结束时的提升分别为 28.46 cm 和 32.81 cm。
