"""Compare named H01 replay trajectories and the source scorer thresholds."""

import argparse
import json
from pathlib import Path

import numpy as np


def up_cosine(pose):
    return 1.0 - 2.0 * np.sum(pose[:, 4:6] ** 2, axis=-1)


def rotation_error_deg(actual, expected):
    aligned_cos = np.abs(np.sum(actual[:, 3:] * expected[:, 3:], axis=-1))
    return np.degrees(2.0 * np.arccos(np.minimum(1.0, aligned_cos)))


def first_time(time, mask):
    selected = time[mask]
    return float(selected[0]) if len(selected) else None


def trajectory_metrics(time, root, box, thresholds):
    fallen = (root[:, 2] < thresholds["fall_pelvis_m"]) | (up_cosine(root) < thresholds["fall_up_cos"])
    after_stance = box[time >= 2.0, 2]
    height_reference = after_stance[0] if len(after_stance) else box[0, 2]
    lift = box[:, 2] - height_reference
    hold_seconds = thresholds["hold_s"]
    tail = time >= time[-1] - hold_seconds - 1e-9
    tail_clears_lift = bool(time[-1] - time[0] >= hold_seconds and np.all(lift[tail] >= thresholds["lift_m"]))
    return {
        "first_fall_threshold_s": first_time(time, fallen),
        "first_lift_threshold_s": first_time(time, (time >= 2.0) & (lift >= thresholds["lift_m"])),
        "peak_carton_rise_m": float(lift.max()), "end_carton_rise_m": float(lift[-1]),
        "final_hold_window_clears_lift_threshold": tail_clears_lift,
        "lowest_pelvis_m": float(root[:, 2].min()), "final_pelvis_m": float(root[-1, 2]),
    }


def compare(parity_path, reference_path):
    provenance = json.loads(reference_path.with_suffix(".json").read_text())
    score_path = Path(provenance["source"]) / "simulation/stage-score.json"
    score = json.loads(score_path.read_text())
    thresholds = score["runtime_snapshot"]["thresholds"]["values"]
    with np.load(parity_path, allow_pickle=False) as data:
        time = data["time"]
        root = data["root_pose"][:, 0]
        box = data["carton_pose"][:, 0]
        joint = data["joint_position"][:, 0]
        ref_root = data["reference_root_pose"]
        ref_box = data["reference_carton_pose"]
        root_dist = np.linalg.norm(root[:, :3] - ref_root[:, :3], axis=-1)
        root_rotation = rotation_error_deg(root, ref_root)
        box_dist = np.linalg.norm(box[:, :3] - ref_box[:, :3], axis=-1)
        joint_error = np.max(np.abs(joint - data["reference_joint_position"]), axis=-1)
        rows = []
        times = sorted({float(x) for x in (0.0, 0.02, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, time[-1]) if x <= time[-1]})
        for point in times:
            i = int(np.argmin(np.abs(time - point)))
            rows.append({
                "time_s": float(time[i]), "pelvis_error_m": float(root_dist[i]),
                "pelvis_angle_error_deg": float(root_rotation[i]), "carton_error_m": float(box_dist[i]),
                "max_joint_error_rad": float(joint_error[i]),
                "native_carton_height_m": float(ref_box[i, 2]), "isaac_carton_height_m": float(box[i, 2]),
                "native_pelvis_height_m": float(ref_root[i, 2]), "isaac_pelvis_height_m": float(root[i, 2]),
            })
        return {
            "replay_seconds": float(time[-1]), "source_score_path": str(score_path),
            "source_score": score["status"], "source_formal_baseline": score.get("formal_baseline"),
            "native_reference_samples": len(provenance["comparisons"]),
            "native_reference_first_nonidentical": provenance["first_nonidentical"],
            "native": trajectory_metrics(time, ref_root, ref_box, thresholds),
            "isaac_lab": trajectory_metrics(time, root, box, thresholds),
            "first_1cm_pelvis_error_s": first_time(time, root_dist >= 0.01),
            "first_1cm_carton_error_s": first_time(time, box_dist >= 0.01),
            "thresholds": {key: thresholds[key] for key in ("fall_pelvis_m", "fall_up_cos", "lift_m", "hold_s")},
            "selected_times": rows,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parity", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = compare(args.parity, args.reference)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({key: value for key, value in report.items() if key != "selected_times"}, indent=2))
