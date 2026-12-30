"""Replay official H01 joint efforts in independent Isaac Lab PhysX clones."""

import argparse
import json
import time
import traceback
from pathlib import Path

from isaaclab.app import AppLauncher


ROOT = Path(__file__).resolve().parent


def args_for_run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--num-envs", type=int, required=True)
    parser.add_argument("--asset", type=Path, default=ROOT / "h01_runtime.usdc")
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument("--warmup-steps", type=int, default=1000)
    parser.add_argument("--window-steps", type=int, default=1000)
    parser.add_argument("--windows", type=int, default=3)
    parser.add_argument("--parity-steps", type=int, default=0)
    parser.add_argument("--control", choices=("effort", "servo", "sonic"), default="effort")
    AppLauncher.add_app_launcher_args(parser)
    args = parser.parse_args()
    if args.num_envs < 1 or args.windows < 1:
        parser.error("positive environment and window counts required")
    if args.warmup_steps % 100 or args.window_steps < 100 or args.window_steps % 100:
        parser.error("warmup and measurement lengths must be multiples of 100 physics steps")
    if args.control == "sonic" and args.num_envs != 1:
        parser.error("the live SONIC behavior check runs one environment")
    args.output.mkdir(parents=True, exist_ok=True)
    return args


def run(args, started):
    import numpy as np
    import omni.physics.tensors as tensors
    import torch
    import carb.settings
    from isaaclab import sim as lab_sim
    from isaaclab.scene import InteractiveScene, InteractiveSceneCfg
    from isaaclab.sensors import TiledCamera, TiledCameraCfg
    from pxr import Gf, PhysxSchema, UsdGeom, UsdPhysics

    metadata = json.loads(args.asset.with_suffix(".json").read_text())
    provenance = json.loads(args.reference.with_suffix(".json").read_text())
    with np.load(args.reference, allow_pickle=False) as bundle:
        reference = {key: bundle[key] for key in (
            "root_pose", "root_velocity", "carton_pose", "carton_velocity",
            "joint_position", "joint_velocity", "generalized_actuator_force",
        )}
        servo_reference = {
            key: bundle[f"motor_servo_{key}"] for key in (
                "target_position", "target_velocity", "kp", "kd", "feedforward", "clip_lo", "clip_hi",
            )
        } if args.control == "servo" else None
    if np.any(reference["root_velocity"][0]) or np.any(reference["carton_velocity"][0]):
        raise ValueError("this benchmark requires zero initial free-body velocities")
    dt = metadata["source"]["timestep"]
    if dt != provenance["physics_dt"] or dt != 0.002:
        raise ValueError(f"unexpected physics timestep {dt}")

    sim = lab_sim.SimulationContext(lab_sim.SimulationCfg(
        device=args.device, dt=dt, use_fabric=True,
        gravity=tuple(metadata["source"]["gravity"]), render_interval=100,
        physx=lab_sim.PhysxCfg(solver_type=1, max_position_iteration_count=16),
    ))
    settings = carb.settings.get_settings()
    settings.set_string("/rtx/rendermode", "RayTracedLighting")
    settings.set_bool("/rtx/multiGpu/enabled", False)
    settings.set_int("/rtx/post/aa/op", 0)
    scene = InteractiveScene(InteractiveSceneCfg(
        num_envs=args.num_envs, env_spacing=20.0, replicate_physics=True,
        filter_collisions=True, clone_in_fabric=False,
    ))
    base = "/World/envs/env_0"
    prim = scene.stage.GetPrimAtPath(base)
    if not prim.GetReferences().AddReference(str(args.asset.resolve()), metadata["template"]):
        raise RuntimeError(f"failed to reference {args.asset}")
    pelvis = scene.stage.GetPrimAtPath(base + metadata["robot_root"].removeprefix(metadata["template"]))
    PhysxSchema.PhysxArticulationAPI.Apply(pelvis).CreateEnabledSelfCollisionsAttr(True)
    ego = next(camera for camera in metadata["cameras"] if camera["name"] == "guobench_ego")
    camera_path = ego["path"].removeprefix(metadata["template"])
    ego_prim = UsdGeom.Xformable(scene.stage.GetPrimAtPath(base + camera_path))
    ego_prim.AddScaleOp(UsdGeom.XformOp.PrecisionDouble).Set(Gf.Vec3d(1.0, 1.0, 1.0))
    scene.clone_environments(copy_from_source=False)
    if args.enable_cameras:
        light = lab_sim.DomeLightCfg(intensity=1700.0)
        light.func("/World/Light", light)
        camera = TiledCamera(TiledCameraCfg(
            prim_path="/World/envs/env_.*" + camera_path,
            spawn=None, width=args.width, height=args.height, data_types=["rgb"],
        ))
    else:
        camera = None
    sim.reset()

    view = tensors.create_simulation_view("torch")
    view.set_subspace_roots("/")
    prefix = "/World/envs/env_*"
    robot = view.create_articulation_view(prefix + metadata["robot_root"].removeprefix(metadata["template"]))
    carton = view.create_rigid_body_view(prefix + metadata["carton"].removeprefix(metadata["template"]))
    if robot.count != args.num_envs or carton.count != args.num_envs:
        raise RuntimeError(f"incomplete PhysX views, robot {robot.count}, carton {carton.count}")
    if robot.get_root_transforms().device != torch.device(args.device):
        raise RuntimeError("PhysX tensor view did not start on the requested CUDA device")
    dof_names = list(robot.shared_metatype.dof_names)
    joint_map = {row["name"]: row for row in metadata["joints"]}
    order = [joint_map[name] for name in dof_names]
    ref_dofs = provenance["joint_qvel_indices"]
    indices = [ref_dofs.index(row["qvel_index"]) for row in order]
    if len(indices) != len(ref_dofs) or len(set(indices)) != len(ref_dofs):
        raise ValueError("Isaac Lab and the native reference do not map one-to-one")

    def on_gpu(array):
        return torch.as_tensor(np.ascontiguousarray(array), device=args.device, dtype=torch.float32)

    device = torch.device(args.device)
    selected = torch.arange(args.num_envs, dtype=torch.int32, device=device)
    selected_cpu = selected.cpu()
    # Non-runtime properties are written on the CPU before stepping the GPU scene.
    armatures = torch.tensor([row["armature"] for row in order]).repeat(args.num_envs, 1)
    friction = torch.tensor([
        [row["frictionloss"], row["frictionloss"], row["damping"]] for row in order
    ]).repeat(args.num_envs, 1, 1)
    robot.set_dof_armatures(armatures, selected_cpu)
    robot.set_dof_friction_properties(friction, selected_cpu)
    q_offset = np.array([row["initial_qpos_offset"] for row in order])
    q_start = on_gpu(reference["joint_position"][0, indices] - q_offset).repeat(args.num_envs, 1)
    qd_start = on_gpu(reference["joint_velocity"][0, indices]).repeat(args.num_envs, 1)
    zero_velocity = torch.zeros((args.num_envs, 6), device=device)

    def ordered_origins(paths):
        ids = [int(str(path).split("/")[3].removeprefix("env_")) for path in paths]
        if sorted(ids) != list(range(args.num_envs)):
            raise ValueError(f"unexpected view paths {paths}")
        return scene.env_origins[ids]

    root_origins = ordered_origins(robot.prim_paths)
    carton_origins = ordered_origins(carton.prim_paths)
    if not torch.equal(root_origins, carton_origins):
        raise RuntimeError("robot and carton view order differs")

    def replicated_pose(pose, origins):
        result = on_gpu(pose[[0, 1, 2, 4, 5, 6, 3]]).repeat(args.num_envs, 1)
        result[:, :3] += origins
        return result

    root_start = replicated_pose(reference["root_pose"][0], root_origins)
    carton_start = replicated_pose(reference["carton_pose"][0], carton_origins)
    other_rigid_bodies = []
    if args.parity_steps:
        for body_id, path in metadata["body_paths"].items():
            if not path.startswith(metadata["template"] + "/Objects/") or path == metadata["carton"]:
                continue
            relative = path.removeprefix(metadata["template"])
            if not scene.stage.GetPrimAtPath(base + relative).HasAPI(UsdPhysics.RigidBodyAPI):
                continue
            rigid = view.create_rigid_body_view(prefix + relative)
            if rigid.count != args.num_envs:
                raise RuntimeError(f"could not reset {path} across all environments")
            pose = np.array(
                metadata["initial_body_positions"][int(body_id)]
                + metadata["initial_body_quaternions_wxyz"][int(body_id)]
            )
            other_rigid_bodies.append((rigid, replicated_pose(pose, ordered_origins(rigid.prim_paths))))
    efforts = on_gpu(reference["generalized_actuator_force"][:, indices])
    if servo_reference is not None:
        q_target = on_gpu(servo_reference["target_position"][:, indices] - q_offset)
        qd_target = on_gpu(servo_reference["target_velocity"][:, indices])
        kp = on_gpu(servo_reference["kp"][:, indices])
        kd = on_gpu(servo_reference["kd"][:, indices])
        feedforward = on_gpu(servo_reference["feedforward"][:, indices])
        effort_low = on_gpu(servo_reference["clip_lo"][:, indices])
        effort_high = on_gpu(servo_reference["clip_hi"][:, indices])
    sonic_bridge = None
    if args.control == "sonic":
        from scipy.spatial.transform import Rotation
        from sonic_bridge import SonicBridge

        sonic_bridge = SonicBridge(Path(provenance["source"]))
        inverse_order = np.argsort(indices)
        root_com_local = robot.get_coms()[0, 0, :3].cpu().numpy()
        root_origin = root_origins[0].cpu().numpy()
    if max(args.warmup_steps, args.window_steps, args.parity_steps) > len(efforts):
        raise ValueError("reference effort stream is shorter than the requested run")

    def reset():
        if sonic_bridge is not None:
            sonic_bridge.reset()
        robot.set_root_transforms(root_start, selected)
        robot.set_root_velocities(zero_velocity, selected)
        robot.set_dof_positions(q_start, selected)
        robot.set_dof_velocities(qd_start, selected)
        carton.set_transforms(carton_start, selected)
        carton.set_velocities(zero_velocity, selected)
        for rigid, pose in other_rigid_bodies:
            rigid.set_transforms(pose, selected)
            rigid.set_velocities(zero_velocity, selected)
        view.update_articulations_kinematic()
        torch.cuda.synchronize(device)

    def physics_step(index):
        if sonic_bridge is not None:
            root_xyzw = robot.get_root_transforms()[0].cpu().numpy().copy()
            root_xyzw[:3] -= root_origin
            root_velocity = robot.get_root_velocities()[0].cpu().numpy().copy()
            root_com_world = Rotation.from_quat(root_xyzw[3:]).apply(root_com_local)
            root_velocity[:3] -= np.cross(root_velocity[3:], root_com_world)
            q = robot.get_dof_positions().clone()
            qd = robot.get_dof_velocities().clone()
            command = sonic_bridge.next_servo(
                index, root_xyzw[[0, 1, 2, 6, 3, 4, 5]], root_velocity,
                (q[0].cpu().numpy() + q_offset)[inverse_order], qd[0].cpu().numpy()[inverse_order],
            )
            command_names = ("target_position", "target_velocity", "kp", "kd", "feedforward", "clip_lo", "clip_hi")
            rows = np.stack([command[key][indices] for key in command_names])
            rows[0] -= q_offset
            target, target_vel, gain_p, gain_d, ff, lo, hi = on_gpu(rows)
            effort = (gain_p * (target - q) + gain_d * (target_vel - qd) + ff).clamp(min=lo, max=hi)
        elif servo_reference is None:
            effort = efforts[index].expand(args.num_envs, -1)
        else:
            position_error = q_target[index] - robot.get_dof_positions()
            velocity_error = qd_target[index] - robot.get_dof_velocities()
            effort = (kp[index] * position_error + kd[index] * velocity_error + feedforward[index]).clamp(
                min=effort_low[index], max=effort_high[index],
            )
        robot.set_dof_actuation_forces(effort, selected)
        sim.step(render=False)

    def sense():
        sim.render()
        camera.update(100 * dt)
        return camera.data.output["rgb"]

    def state():
        root = robot.get_root_transforms().clone()
        root[:, :3] -= root_origins
        box = carton.get_transforms().clone()
        box[:, :3] -= carton_origins
        joints = robot.get_dof_positions().cpu().numpy().copy() + q_offset
        return root[:, [0, 1, 2, 6, 3, 4, 5]].cpu().numpy(), box[:, [0, 1, 2, 6, 3, 4, 5]].cpu().numpy(), joints

    reset()
    initial = state()
    init_errors = {
        "pelvis_xyz_max_m": float(np.max(np.abs(initial[0][:, :3] - reference["root_pose"][0, :3]))),
        "carton_xyz_max_m": float(np.max(np.abs(initial[1][:, :3] - reference["carton_pose"][0, :3]))),
        "joint_max_rad": float(np.max(np.abs(initial[2] - reference["joint_position"][0, indices]))),
    }
    if max(init_errors.values()) > 0.001:
        raise RuntimeError(f"official initial state mismatch {init_errors}")
    print(f"H01_READY {args.num_envs} {dof_names} {init_errors}", flush=True)

    for index in range(args.warmup_steps):
        physics_step(index)
        if camera is not None and (index + 1) % 100 == 0:
            sense()
    torch.cuda.synchronize(device)
    if camera is not None:
        image = sense()
        expected = (args.num_envs, args.height, args.width, 3)
        if tuple(image.shape) != expected or image.device != device or not image.flatten(1).any(dim=1).all().item():
            raise RuntimeError(f"invalid RGB sensor output {image.shape} {image.device}")
        image_info = {"shape": list(image.shape), "device": str(image.device), "dtype": str(image.dtype)}
    else:
        image_info = None
    print(f"H01_WARM {image_info}", flush=True)

    torch.cuda.reset_peak_memory_stats(device)
    windows = []
    measurement_start = time.time()
    for repeat in range(args.windows):
        reset()
        begin = time.perf_counter()
        blocks = []
        for start in range(0, args.window_steps, 100):
            t0 = time.perf_counter()
            for index in range(start, start + 100):
                physics_step(index)
            torch.cuda.synchronize(device)
            t1 = time.perf_counter()
            if camera is not None:
                sense()
                torch.cuda.synchronize(device)
            blocks.append([t1 - t0, time.perf_counter() - t1])
        window = {"steps_per_env": args.window_steps, "wall_s": time.perf_counter() - begin, "blocks_s": blocks}
        windows.append(window)
        print(f"H01_WINDOW {repeat + 1} {window['wall_s']:.3f}s", flush=True)
    measurement_end = time.time()

    if args.parity_steps:
        reset()
        sample_steps = [0]
        states = [state()]
        for index in range(args.parity_steps):
            physics_step(index)
            step = index + 1
            if step <= 10 or step % 10 == 0 or step == args.parity_steps:
                sample_steps.append(step)
                states.append(state())
        roots, boxes, joints = map(np.stack, zip(*states))
        selected_steps = np.array(sample_steps)
        if not all(np.isfinite(value).all() for value in (roots, boxes, joints)):
            raise RuntimeError("non-finite state in physics replay")
        np.savez_compressed(
            args.output / "parity.npz", step=selected_steps, time=selected_steps * dt,
            root_pose=roots, carton_pose=boxes, joint_position=joints, joint_names=dof_names,
            reference_root_pose=reference["root_pose"][selected_steps],
            reference_carton_pose=reference["carton_pose"][selected_steps],
            reference_joint_position=reference["joint_position"][selected_steps][:, indices],
        )
    if sonic_bridge is not None:
        sonic_bridge.close()
    summary = {
        "num_envs": args.num_envs, "device": str(device), "gpu_name": torch.cuda.get_device_name(device),
        "torch": torch.__version__, "physics_dt": dt, "gpu_physx": True, "fabric": True,
        "camera": image_info, "camera_period_s": 100 * dt if camera is not None else None,
        "renderer": "RTX Real-Time" if camera is not None else None,
        "control": args.control,
        "scene_objects_reset_per_env": 1 + len(other_rigid_bodies),
        "asset": str(args.asset.resolve()), "reference": str(args.reference.resolve()),
        "initial_errors": init_errors, "startup_s": measurement_start - started,
        "measurement_time_range": [measurement_start, measurement_end], "windows": windows,
        "torch_peak_reserved_mib": torch.cuda.max_memory_reserved(device) / 2**20,
    }
    (args.output / "result.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    start = time.time()
    options = args_for_run()
    app = AppLauncher(options, multi_gpu=False).app
    try:
        run(options, start)
    except BaseException:
        (options.output / "error.txt").write_text(traceback.format_exc())
        raise
    finally:
        app.close(wait_for_replicator=False, skip_cleanup=True)
