"""CPU-only native H01 stored-policy replay with full 500 Hz actuation capture.

Usage: SIM_PYTHON capture_h01.py --source RUN_DIR --output OUTPUT_DIR --seconds 4
State rows are initial + post-step; applied_ctrl[i] drives state[i] -> state[i+1].
No renderer, remote policy, or GPU is instantiated. No source artifacts are edited.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--seconds', type=float, default=4., help='Total including native 2s stance')
    a = p.parse_args()
    request = read(a.source/'request.json')
    config = read(a.source/'capture-config.json')
    sys.path[:0] = [request['service_dir'], config['batch_dir'], config['scoring_dir'],
                    config['humanoidbench_dir'], config['controller_dir']]
    import numpy as np
    import mujoco as mj
    from native_worker import load_environment, restore
    from action_tools import control_actions
    from g1_humanoidbench_bridge import SonicAdapter
    from sonic_policy_backend import SonicMotionEncoder, SonicPolicyBackend
    from simulation_visibility import apply_live_visibility
    ck = read(a.source/'checkpoint.json')
    task = read(config['assets_manifest'])['tasks'][request['internal_task']]
    case = task['cases'][request['trial']]
    a.output.mkdir(parents=True, exist_ok=False)
    with np.load(a.source/'simulation/trajectory/policy-requests.npz', allow_pickle=False) as z:
        packets = {k: z[k].copy() for k in z.files}
    env = load_environment(task)
    adapter = SonicAdapter(env, Path(config['sonic_root']))
    restore(env, adapter, case)
    apply_live_visibility(env.model, mj, request['internal_task'])
    if request['internal_task'] in config.get('camera_overrides', {}):
        from camera_profile import apply_camera
        apply_camera(env, config['camera_overrides'][request['internal_task']])
    encoder = SonicMotionEncoder(sonic_root=Path(config['sonic_root']))
    controller = SonicPolicyBackend(env.model, env.data, adapter, sonic_root=Path(config['sonic_root']))
    # Both native ONNX modules explicitly use CPUExecutionProvider.
    spec = mj.mjtState.mjSTATE_INTEGRATION
    nstate = mj.mj_stateSize(env.model, spec)
    carton = env.model.body('H_carton').id
    cj = int(env.model.body_jntadr[carton])
    cqa, cva = int(env.model.jnt_qposadr[cj]), int(env.model.jnt_dofadr[cj])
    rootj = env.model.joint('g1_floating_base_joint').id
    rqa, rva = int(env.model.jnt_qposadr[rootj]), int(env.model.jnt_dofadr[rootj])
    maxsteps = min(round(a.seconds/.002), 1000+100*len(packets['actions']))
    rows = {k: [] for k in ['time','integration_state','qpos','qvel','joint_position','joint_velocity',
                            'root_pose','root_velocity','carton_pose','carton_velocity']}
    controls, forces, generalized, commands, contacts = [], [], [], [], []
    servo = {k: [] for k in ['target_position','target_velocity','kp','kd','feedforward','clip_lo','clip_hi']}
    servo_error = []
    def snapshot():
        d = env.data
        state = np.empty(nstate); mj.mj_getState(env.model, d, state, spec)
        for k, v in dict(time=d.time, integration_state=state, qpos=d.qpos.copy(), qvel=d.qvel.copy(),
                         joint_position=d.qpos[adapter.qa].copy(), joint_velocity=d.qvel[adapter.va].copy(),
                         root_pose=d.qpos[rqa:rqa+7].copy(), root_velocity=d.qvel[rva:rva+6].copy(),
                         carton_pose=d.qpos[cqa:cqa+7].copy(), carton_velocity=d.qvel[cva:cva+6].copy()).items():
            rows[k].append(v)
    snapshot()
    mj.mj_saveModel(env.model, str(a.output/'scene.mjb'))
    pose=env.data.qpos[adapter.qa].copy(); q=np.tile(pose[:29],(10,1)); dq=np.zeros_like(q)
    rs=slice(adapter.rootqa+3,adapter.rootqa+7); quats=np.tile(env.data.qpos[rs],(10,1))
    encoder.reset_heading(quats[0],quats[0]); controller.history.clear(); controller.last_action[:]=0
    controller.policy_ticks=0; controller.previous_time=None
    def execute(command, preparation=False):
        commands.append(np.asarray(command).copy())
        for _ in range(min(10,maxsteps-len(controls))):
            adapter.apply_command(command)
            motors=np.asarray(command)[:215].reshape(43,5)
            target=motors[:,0].copy();target[29:]=adapter.hand_targets
            velocity=motors[:,1].copy();velocity[29:]=0.
            kp=motors[:,2].copy();kp[29:]=adapter.hand_kp
            kd=motors[:,3].copy();kd[29:]=adapter.hand_kd
            ff=motors[:,4].copy();ff[29:]=0.
            lo=adapter.limits[:,0].copy();hi=adapter.limits[:,1].copy()
            lo[29:]=adapter.hand_effort_limits[0];hi[29:]=adapter.hand_effort_limits[1]
            for key,value in zip(servo,[target,velocity,kp,kd,ff,lo,hi],strict=True):servo[key].append(value)
            reconstructed=np.clip(kp*(target-env.data.qpos[adapter.qa])+kd*(velocity-env.data.qvel[adapter.va])+ff,lo,hi)
            servo_error.append(float(np.max(np.abs(reconstructed-env.data.ctrl[adapter.acts]))))
            controls.append(env.data.ctrl[adapter.acts].copy())
            # Contacts describe the state before this transition, with geom IDs.
            contacts.append([(int(c.geom1),int(c.geom2)) for c in env.data.contact])
            env.step()
            forces.append(env.data.actuator_force[adapter.acts].copy())
            generalized.append(env.data.qfrc_actuator[adapter.va].copy())
            if preparation: adapter.check()
            snapshot()
    try:
        for _ in range(100):
            if len(controls)>=maxsteps: break
            token,_=encoder.encode_g1(q,dq,quats,env.data.qpos[rs],playing=False)
            command,_=controller.step(token,pose[29:]); execute(command,True)
        for packet in packets['actions']:
            if len(controls)>=maxsteps: break
            # Native RGB synchronization calls mj_forward before each 5 Hz
            # request. This affects solver-derived state despite no rendering.
            mj.mj_forward(env.model, env.data)
            for row in control_actions(packet,ck['spec'].get('native_rate_hz',30),ck['spec'].get('action_horizon',30))[:10]:
                if len(controls)>=maxsteps: break
                command,_=controller.step(row[:64],row[64:]); execute(command)
    finally:
        controller.close()
    # Keep ragged contacts pickle-free by flattening with offsets.
    offsets=np.r_[0,np.cumsum([len(x) for x in contacts])]
    pairs=np.asarray([x for step in contacts for x in step],dtype=np.int32).reshape(-1,2)
    np.savez_compressed(a.output/'reference.npz', **{k:np.asarray(v) for k,v in rows.items()},
        applied_ctrl=np.asarray(controls), actuator_force=np.asarray(forces),
        generalized_actuator_force=np.asarray(generalized), sonic_command=np.asarray(commands),
        contact_offsets=offsets, contact_geom_pairs=pairs,
        **{'motor_servo_'+k:np.asarray(v) for k,v in servo.items()},
        joint_names=np.asarray(adapter.names), state_spec=int(spec))
    # Compare every common 50 Hz native sample, retaining first divergence.
    with np.load(a.source/'simulation/trajectory/states.npz',allow_pickle=False) as z:
        original_times=z['timestamps']; original_states=z['states']
    comparisons=[]
    reference_data=mj.MjData(env.model)
    for t, state in zip(original_times,original_states):
        i=round(float(t)/.002)
        if i>=len(rows['time']): continue
        if abs(rows['time'][i]-t)>1e-8: continue
        delta=np.abs(rows['integration_state'][i]-state)
        mj.mj_setState(env.model,reference_data,state,spec)
        comparisons.append(dict(time=float(t), bytes_equal=bool(np.array_equal(rows['integration_state'][i],state)), max_abs=float(delta.max()),
            joint_q_max_abs=float(np.abs(rows['joint_position'][i]-reference_data.qpos[adapter.qa]).max()),
            root_position_max_abs=float(np.abs(rows['root_pose'][i][:3]-reference_data.qpos[rqa:rqa+3]).max()),
            carton_position_max_abs=float(np.abs(rows['carton_pose'][i][:3]-reference_data.qpos[cqa:cqa+3]).max())))
    mapping=[dict(name=mj.mj_id2name(env.model,mj.mjtObj.mjOBJ_JOINT,j),type=int(env.model.jnt_type[j]),
                  qposadr=int(env.model.jnt_qposadr[j]),dofadr=int(env.model.jnt_dofadr[j])) for j in range(env.model.njnt)]
    meta=dict(schema='native-h01-applied-effort-500hz-v1',source=str(a.source),physics_dt=.002,
              state_timing='initial row then post-step; applied_ctrl[i] drives state[i] to state[i+1]',
              quaternion_order='wxyz',root_velocity='native free-joint qvel, angular component is local',
              preparation_steps=1000,steps=len(controls),case=case,initial_sha256=sha(case['path']),
              model_sha256=sha(task['model']),policy_requests_sha256=sha(a.source/'simulation/trajectory/policy-requests.npz'),
              sonic_provenance=controller.provenance,grasp_assist_enabled=adapter.grasp_assist.enabled,
              joint_mapping=mapping,actuator_ids=adapter.acts.tolist(),joint_qpos_indices=adapter.qa.tolist(),
              joint_qvel_indices=adapter.va.tolist(),geom_names=[mj.mj_id2name(env.model,mj.mjtObj.mjOBJ_GEOM,i) for i in range(env.model.ngeom)],
              comparisons=comparisons,first_nonidentical=next((v for v in comparisons if not v['bytes_equal']),None),
              success_claim=False)
    meta['motor_servo']=dict(formula='clip(kp*(target_position-q)+kd*(target_velocity-dq)+feedforward,clip_lo,clip_hi)',
        timing='one row per physics transition; effective hand targets after native slew update',
        max_ctrl_reconstruction_error=max(servo_error,default=0.))
    (a.output/'reference.json').write_text(json.dumps(meta,indent=2)+'\n')
    print(json.dumps(dict(output=str(a.output),steps=len(controls),compared_samples=len(comparisons),first_nonidentical=meta['first_nonidentical'])))
    env.close()


if __name__=='__main__': main()
