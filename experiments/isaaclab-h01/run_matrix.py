"""Run the H01 camera A/B on one GPU and capture board-level VRAM samples."""

import argparse
import csv
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent
ISAAC_PYTHON = ROOT.parent.parent / "HumanoidDojo-Benchmark/envs/eval-isaac/bin/python"
LAB = ROOT / "IsaacLab-2.3.2/source/isaaclab"
NVIDIA_ICD = Path("/etc/vulkan/icd.d/nvidia_icd.json")


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--python", type=Path, default=ISAAC_PYTHON)
    parser.add_argument("--gpu", type=int, default=1)
    parser.add_argument("--counts", type=int, nargs="+", default=[4, 8, 16, 32])
    parser.add_argument("--camera", choices=["off", "on", "both"], default="both")
    parser.add_argument("--asset", type=Path, default=ROOT / "h01_runtime.usdc")
    parser.add_argument("--reference", type=Path, default=ROOT / "reference-servo/reference.npz")
    parser.add_argument("--warmup-steps", type=int, default=1000)
    parser.add_argument("--window-steps", type=int, default=1500)
    parser.add_argument("--windows", type=int, default=3)
    parser.add_argument("--parity-steps", type=int, default=0)
    parser.add_argument("--control", choices=["effort", "servo", "sonic"], default="servo")
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument("--timeout", type=int, default=450)
    return parser.parse_args()


def gpu_sample(index):
    out = subprocess.check_output([
        "nvidia-smi", "-i", str(index),
        "--query-gpu=uuid,pci.bus_id,memory.total,memory.used,utilization.gpu,power.draw",
        "--format=csv,noheader,nounits",
    ], text=True, timeout=5)
    uuid, bus, total, used, utilization, power = [value.strip() for value in out.strip().split(",")]
    return [time.time(), uuid, bus, int(total), int(used), int(utilization), float(power)]


def summarize(result, base, samples):
    start, end = result["measurement_time_range"]
    in_window = [row for row in samples if start <= row[0] <= end]
    wall = sum(window["wall_s"] for window in result["windows"])
    steps = sum(window["steps_per_env"] for window in result["windows"])
    blocks = [block for window in result["windows"] for block in window["blocks_s"]]
    return {
        "num_envs": result["num_envs"], "camera": result["camera"] is not None,
        "aggregate_physics_steps_s": result["num_envs"] * steps / wall,
        "aggregate_50hz_control_steps_s": result["num_envs"] * steps / (10 * wall),
        "aggregate_sim_seconds_s": result["num_envs"] * steps * result["physics_dt"] / wall,
        "windows_control_steps_s": [
            result["num_envs"] * row["steps_per_env"] / (10 * row["wall_s"]) for row in result["windows"]
        ],
        "wall_s": wall, "physics_and_effort_ms_per_100_steps": 1000 * statistics.mean(row[0] for row in blocks),
        "tiled_rgb_ms_per_frame_batch": 1000 * statistics.mean(row[1] for row in blocks) if result["camera"] else None,
        "camera_wall_fraction": sum(row[1] for row in blocks) / wall if result["camera"] else None,
        "gpu_uuid": base[1], "gpu_pci_bus": base[2], "board_total_mib": base[3],
        "board_idle_mib": base[4], "board_peak_mib": max(row[4] for row in samples),
        "board_steady_peak_mib": max((row[4] for row in in_window), default=None),
        "gpu_steady_mean_util_percent": statistics.mean(row[5] for row in in_window) if in_window else None,
        "steady_sample_count": len(in_window), "startup_s": result["startup_s"],
    }


def run_case(args, count, camera):
    folder = args.output / f"{'camera' if camera else 'physics'}-{count:02d}"
    folder.mkdir(parents=True)
    base = gpu_sample(args.gpu)
    baseline_other = {i: gpu_sample(i) for i in range(int(subprocess.check_output([
        "nvidia-smi", "--query-gpu=count", "--format=csv,noheader,nounits",
    ], text=True).splitlines()[0])) if i != args.gpu}
    samples = [base]
    other_samples = {i: [row] for i, row in baseline_other.items()}
    errors = []
    stop = threading.Event()

    def monitor():
        while not stop.wait(0.15):
            try:
                samples.append(gpu_sample(args.gpu))
                for index in other_samples:
                    other_samples[index].append(gpu_sample(index))
            except (subprocess.SubprocessError, ValueError) as error:
                errors.append(str(error))

    env = os.environ.copy()
    env.update(
        CUDA_DEVICE_ORDER="PCI_BUS_ID", CUDA_VISIBLE_DEVICES=base[1],
        OMNI_KIT_ACCEPT_EULA="YES", PYTHONUNBUFFERED="1",
        OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", PXR_WORK_THREAD_LIMIT="8",
        ENABLE_CAMERAS="0", LIVESTREAM="0",
        PYTHONPATH=os.pathsep.join(map(str, [ROOT / "deps-cu128", ROOT / "deps-lab", LAB])),
    )
    if NVIDIA_ICD.exists():
        env["VK_DRIVER_FILES"] = str(NVIDIA_ICD)
        env["VK_ICD_FILENAMES"] = str(NVIDIA_ICD)
    command = [
        str(args.python), str(ROOT / "benchmark_h01.py"), "--headless", "--device", "cuda:0",
        f"--kit_args=--/renderer/activeGpu={args.gpu} --/physics/cudaDevice=0",
        "--num-envs", str(count), "--asset", str(args.asset.resolve()), "--reference", str(args.reference.resolve()),
        "--output", str(folder.resolve()), "--warmup-steps", str(args.warmup_steps),
        "--window-steps", str(args.window_steps), "--windows", str(args.windows),
        "--parity-steps", str(args.parity_steps), "--width", str(args.width), "--height", str(args.height),
        "--control", args.control,
    ]
    if camera:
        command.append("--enable_cameras")
    print(f"H01 START {folder.name} {base[1]} idle={base[4]} MiB", flush=True)
    thread = threading.Thread(target=monitor)
    thread.start()
    try:
        with (folder / "kit.log").open("w") as log:
            completed = subprocess.run(command, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=args.timeout)
    finally:
        stop.set()
        thread.join()
        for index, rows in [(args.gpu, samples), *other_samples.items()]:
            with (folder / f"gpu-{index}.csv").open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["epoch_s", "uuid", "pci_bus", "total_mib", "used_mib", "util_percent", "power_w"])
                writer.writerows(rows)
    data = folder / "result.json"
    if completed.returncode or not data.exists():
        print(f"H01 FAILED {folder} exit={completed.returncode}", flush=True)
        return {"case": folder.name, "failed": True, "exit": completed.returncode}
    result = summarize(json.loads(data.read_text()), base, samples)
    result["case"] = folder.name
    result["monitor_errors"] = errors
    result["other_gpu_memory"] = {
        str(index): {"baseline_mib": rows[0][4], "peak_mib": max(row[4] for row in rows)}
        for index, rows in other_samples.items()
    }
    (folder / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)
    return result


def main():
    args = options()
    args.output.mkdir(parents=True, exist_ok=True)
    modes = {"off": [False], "on": [True], "both": [False, True]}[args.camera]
    results = []
    for count in args.counts:
        for camera in modes:
            try:
                results.append(run_case(args, count, camera))
            except subprocess.TimeoutExpired as error:
                results.append({"num_envs": count, "camera": camera, "failed": True, "timeout_s": error.timeout})
            (args.output / "matrix.json").write_text(json.dumps(results, indent=2) + "\n")
    if any(result.get("failed") for result in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
