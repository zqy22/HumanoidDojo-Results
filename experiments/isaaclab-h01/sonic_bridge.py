"""CPU SONIC decoder shadow bridge driven exclusively by external physics.

Call next_servo at EVERY .002s transition, starting at step zero. Inputs use
canonical MuJoCo joint order; root pose is xyz+wxyz and root velocity is world
linear xyz + world angular xyz. No MuJoCo physics is integrated by this bridge.
"""
import argparse
import json
from pathlib import Path
import sys
import numpy as np


class SonicBridge:
    def __init__(self, source: Path):
        source=Path(source)
        read=lambda p:json.loads(Path(p).read_text())
        request=read(source/'request.json');config=read(source/'capture-config.json')
        sys.path[:0]=[request['service_dir'],config['batch_dir'],config['scoring_dir'],
                      config['humanoidbench_dir'],config['controller_dir']]
        from native_worker import load_environment,restore
        from action_tools import control_actions
        from g1_humanoidbench_bridge import SonicAdapter
        from sonic_policy_backend import SonicPolicyBackend,SonicMotionEncoder
        task=read(config['assets_manifest'])['tasks'][request['internal_task']]
        self.env=load_environment(task)
        self.adapter=SonicAdapter(self.env,Path(config['sonic_root']))
        restore(self.env,self.adapter,task['cases'][request['trial']])
        if self.adapter.grasp_assist.enabled:
            raise ValueError('Shadow bridge requires native grasp assistance disabled')
        self.controller=SonicPolicyBackend(self.env.model,self.env.data,self.adapter,sonic_root=Path(config['sonic_root']))
        self.encoder=SonicMotionEncoder(sonic_root=Path(config['sonic_root']))
        a=self.adapter;d=self.env.data
        self.joint_names=list(a.names)
        self.initial_joint_position=d.qpos[a.qa].copy()
        self.initial_joint_velocity=d.qvel[a.va].copy()
        self.initial_root_pose=d.qpos[a.rootqa:a.rootqa+7].copy()
        self.initial_root_velocity_native=d.qvel[a.rootva:a.rootva+6].copy()
        self.stance_pose=self.initial_joint_position.copy()
        self.stance_q=np.tile(self.stance_pose[:29],(10,1))
        self.stance_dq=np.zeros_like(self.stance_q)
        self.stance_quats=np.tile(self.initial_root_pose[3:],(10,1))
        self.encoder.reset_heading(self.stance_quats[0],self.stance_quats[0])
        self.controller.history.clear();self.controller.last_action[:]=0
        self.controller.policy_ticks=0;self.controller.previous_time=None
        ck=read(source/'checkpoint.json')
        with np.load(source/'simulation/trajectory/policy-requests.npz',allow_pickle=False) as z:
            self.actions=z['actions'].copy()
        self.action_rows=[control_actions(x,ck['spec'].get('native_rate_hz',30),ck['spec'].get('action_horizon',30))[:10] for x in self.actions]
        self.next_step=0;self.command=None
        self.provenance=dict(controller=self.controller.provenance,no_shadow_physics=True,
                             decoder_hz=50,servo_hz=500,stance_steps=1000,
                             policy='stored Pi05 open-loop high-level actions; live SONIC feedback')

    def reset(self):
        """Cheaply reset history/stance/hand state; retain model and ONNX sessions."""
        a=self.adapter;d=self.env.data
        d.time=0.
        d.qpos[a.qa]=self.initial_joint_position
        d.qvel[a.va]=self.initial_joint_velocity
        d.qpos[a.rootqa:a.rootqa+7]=self.initial_root_pose
        d.qvel[a.rootva:a.rootva+6]=self.initial_root_velocity_native
        a.hand_targets[:]=self.initial_joint_position[29:]
        a.last_command=None
        self.encoder.reset_heading(self.stance_quats[0],self.stance_quats[0])
        self.controller.history.clear();self.controller.last_action[:]=0
        self.controller.policy_ticks=0;self.controller.previous_time=None
        self.next_step=0;self.command=None
        return self

    @staticmethod
    def rotation(quat):
        w,x,y,z=np.asarray(quat,dtype=np.float64)
        return np.array([[1-2*(y*y+z*z),2*(x*y-z*w),2*(x*z+y*w)],
                         [2*(x*y+z*w),1-2*(x*x+z*z),2*(y*z-x*w)],
                         [2*(x*z-y*w),2*(y*z+x*w),1-2*(x*x+y*y)]])

    def next_servo(self,step,root_pose_wxyz,root_velocity_world_xyz_ang,
                   joint_position_mujoco_order,joint_velocity_mujoco_order):
        if step!=self.next_step:
            raise ValueError(f'Expected physics step {self.next_step}, got {step}; call every500Hz tick')
        a=self.adapter;d=self.env.data
        pose=np.asarray(root_pose_wxyz,dtype=np.float64)
        vel=np.asarray(root_velocity_world_xyz_ang,dtype=np.float64)
        q=np.asarray(joint_position_mujoco_order,dtype=np.float64)
        dq=np.asarray(joint_velocity_mujoco_order,dtype=np.float64)
        if pose.shape!=(7,) or vel.shape!=(6,) or q.shape!=(43,) or dq.shape!=(43,):
            raise ValueError('Expected pose7, worldvelocity6, joint43, jointvelocity43')
        if not all(np.isfinite(x).all() for x in (pose,vel,q,dq)):
            raise ValueError('Nonfinite external physics feedback')
        d.qpos[a.rootqa:a.rootqa+7]=pose
        d.qvel[a.rootva:a.rootva+3]=vel[:3]
        d.qvel[a.rootva+3:a.rootva+6]=self.rotation(pose[3:]).T@vel[3:]
        d.qpos[a.qa]=q;d.qvel[a.va]=dq
        # Match repeated addition in native mj_step, not step*.002 rounding.
        if step%10==0:
            if step<1000:
                token,_=self.encoder.encode_g1(self.stance_q,self.stance_dq,self.stance_quats,pose[3:],playing=False)
                self.command,_=self.controller.step(token,self.stance_pose[29:])
            else:
                scored=step-1000
                if scored//100>=len(self.action_rows):raise IndexError('Stored policy action sequence exhausted')
                row=self.action_rows[scored//100][scored%100//10]
                self.command,_=self.controller.step(row[:64],row[64:])
        # Writes only shadow controls and hand servo state; never calls mj_step.
        a.apply_command(self.command)
        motors=np.asarray(self.command)[:215].reshape(43,5)
        target=motors[:,0].copy();target[29:]=a.hand_targets
        velocity=motors[:,1].copy();velocity[29:]=0.
        kp=motors[:,2].copy();kp[29:]=a.hand_kp
        kd=motors[:,3].copy();kd[29:]=a.hand_kd
        ff=motors[:,4].copy();ff[29:]=0.
        lo=a.limits[:,0].copy();hi=a.limits[:,1].copy()
        lo[29:]=a.hand_effort_limits[0];hi[29:]=a.hand_effort_limits[1]
        self.next_step+=1;d.time+=.002
        return dict(target_position=target,target_velocity=velocity,kp=kp,kd=kd,
                    feedforward=ff,clip_lo=lo,clip_hi=hi,
                    native_command=self.command.copy(),hand_targets=a.hand_targets.copy())

    def close(self):
        self.controller.close();self.env.close()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source',type=Path,required=True)
    p.add_argument('--reference',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    args=p.parse_args();bridge=SonicBridge(args.source)
    with np.load(args.reference/'reference.npz',allow_pickle=False) as archive:
        needed=['applied_ctrl','root_pose','root_velocity','joint_position','joint_velocity','sonic_command']
        needed+=['motor_servo_'+k for k in ['target_position','target_velocity','kp','kd','feedforward','clip_lo','clip_hi']]
        z={k:archive[k] for k in needed}
    raw_errors=[];servo_errors=[]
    try:
        for i in range(len(z['applied_ctrl'])):
            pose=z['root_pose'][i];v=z['root_velocity'][i].copy()
            v[3:]=bridge.rotation(pose[3:])@v[3:]
            result=bridge.next_servo(i,pose,v,z['joint_position'][i],z['joint_velocity'][i])
            if i%10==0:raw_errors.append(float(np.max(np.abs(result['native_command']-z['sonic_command'][i//10]))))
            servo_errors.append(max(float(np.max(np.abs(result[k]-z['motor_servo_'+k][i]))) for k in
                ['target_position','target_velocity','kp','kd','feedforward','clip_lo','clip_hi']))
        bridge.reset()
        reset_errors=[]
        for i in range(min(120,len(z['applied_ctrl']))):
            pose=z['root_pose'][i];v=z['root_velocity'][i].copy()
            v[3:]=bridge.rotation(pose[3:])@v[3:]
            result=bridge.next_servo(i,pose,v,z['joint_position'][i],z['joint_velocity'][i])
            reset_errors.append(float(np.max(np.abs(result['native_command']-z['sonic_command'][i//10]))))
    finally:bridge.close()
    report=dict(schema='sonic-external-feedback-shadow-validation-v1',steps=len(servo_errors),
                command_ticks=len(raw_errors),max_command_error=max(raw_errors),max_servo_error=max(servo_errors),
                first_nonzero_command_tick=next((i for i,x in enumerate(raw_errors) if x!=0.),None),
                reset_test_steps=len(reset_errors),reset_max_command_error=max(reset_errors),
                provenance=bridge.provenance)
    args.output.write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report))


if __name__=='__main__':main()
