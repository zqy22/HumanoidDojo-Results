"""CPU-only H01 MJCF-data -> USD experiment exporter. No equivalence claim.
Run using eval-isaac Python; authors USD in a separate Python with pxr.
"""
import argparse,json,pickle,subprocess,sys
from pathlib import Path
import numpy as np

def extract(model,initial):
 import mujoco
 m=mujoco.MjModel.from_binary_path(str(model)); d=mujoco.MjData(m)
 z=np.load(initial)
 for k in z.files:
  if k.startswith('model_') and hasattr(m,k[6:]):getattr(m,k[6:])[:]=z[k]
 for k in z.files:
  if k.startswith('data_') and hasattr(d,k[5:]):getattr(d,k[5:])[:]=z[k]
 mujoco.mj_forward(m,d)
 ma=['body_parentid','body_mass','body_inertia','body_ipos','body_iquat','body_jntadr','body_jntnum','jnt_type','jnt_bodyid','jnt_pos','jnt_axis','jnt_range','jnt_limited','jnt_qposadr','jnt_dofadr','dof_damping','dof_frictionloss','dof_armature','geom_type','geom_bodyid','geom_size','geom_pos','geom_quat','geom_contype','geom_conaffinity','geom_rgba','geom_friction','geom_dataid','mesh_vertadr','mesh_vertnum','mesh_faceadr','mesh_facenum','mesh_vert','mesh_face','actuator_trnid','actuator_gainprm','actuator_biasprm','actuator_forcerange','actuator_ctrllimited','actuator_ctrlrange','cam_bodyid','cam_pos','cam_quat','cam_fovy','exclude_signature','geom_group','geom_margin','geom_gap','geom_condim']
 out={k:np.array(getattr(m,k)) for k in ma}
 for k in ['xpos','xquat','xmat','qpos','qvel','ctrl','cam_xpos','cam_xmat']:out[k]=np.array(getattr(d,k))
 out['names']={typ:[mujoco.mj_id2name(m,getattr(mujoco.mjtObj,'mjOBJ_'+typ.upper()),i) or f'{typ}_{i}' for i in range(getattr(m,'n'+{'body':'body','joint':'jnt','geom':'geom','camera':'cam','actuator':'u'}[typ]))] for typ in ['body','joint','geom','camera','actuator']}
 out['source']={'model':str(model),'initial':str(initial),'mujoco_version':mujoco.__version__,'gravity':m.opt.gravity.tolist(),'timestep':m.opt.timestep}
 return out

def author(x,out,visuals,parity=False):
 from pxr import Usd,UsdGeom,UsdPhysics,Gf,Sdf,UsdShade,Tf
 def vec(v):return Gf.Vec3f(*map(float,v))
 def quat(v):return Gf.Quatf(float(v[0]),vec(v[1:]))
 def mat(p,q):return Gf.Matrix4d().SetRotate(Gf.Quatd(float(q[0]),Gf.Vec3d(*map(float,q[1:])))).SetTranslateOnly(Gf.Vec3d(*map(float,p)))
 def transform(prim,p,q):
  a=UsdGeom.Xformable(prim);a.AddTranslateOp().Set(Gf.Vec3d(*map(float,p)));a.AddOrientOp().Set(quat(q))
 def frame(axis):
  a=np.asarray(axis,dtype=float);a/=np.linalg.norm(a);return Gf.Rotation(Gf.Vec3d(1,0,0),Gf.Vec3d(*a)).GetQuat()
 out=Path(out);out.parent.mkdir(parents=True,exist_ok=True)
 s=Usd.Stage.CreateNew(str(out));root=UsdGeom.Xform.Define(s,'/H01');s.SetDefaultPrim(root.GetPrim());UsdGeom.SetStageUpAxis(s,UsdGeom.Tokens.z);UsdGeom.SetStageMetersPerUnit(s,1.)
 UsdGeom.Xform.Define(s,'/H01/Robot');UsdGeom.Xform.Define(s,'/H01/Robot/Joints');UsdGeom.Xform.Define(s,'/H01/Scene');UsdGeom.Xform.Define(s,'/H01/Objects')
 paths={0:'/H01/Scene/world'};dynamic={};robot=[]
 for b,name in enumerate(x['names']['body']):
  if b==0:continue
  isrobot=name.startswith('g1_'); movable=bool(x['body_jntnum'][b]) or dynamic.get(int(x['body_parentid'][b]),False);dynamic[b]=movable
  path=('/H01/Robot/' if isrobot else '/H01/Objects/' if movable else '/H01/Scene/')+name;paths[b]=path
  prim=UsdGeom.Xform.Define(s,path).GetPrim();transform(prim,x['xpos'][b],x['xquat'][b])
  if movable:
   UsdPhysics.RigidBodyAPI.Apply(prim);mass=UsdPhysics.MassAPI.Apply(prim);mass.CreateMassAttr(max(float(x['body_mass'][b]),1e-7));mass.CreateCenterOfMassAttr(vec(x['body_ipos'][b]));mass.CreateDiagonalInertiaAttr(vec(np.maximum(x['body_inertia'][b],1e-10)));mass.CreatePrincipalAxesAttr(quat(x['body_iquat'][b]))
  if isrobot:robot.append(name)
 UsdGeom.Xform.Define(s,paths[0])
 UsdPhysics.ArticulationRootAPI.Apply(s.GetPrimAtPath('/H01/Robot/g1_pelvis'))
 geom_count=0
 for g,name in enumerate(x['names']['geom']):
  collision=bool(x['geom_contype'][g] or x['geom_conaffinity'][g]);b=int(x['geom_bodyid'][g]);typ=int(x['geom_type'][g]);sz=x['geom_size'][g]
  if not collision and not visuals:continue
  path=paths[b]+f'/geoms/g{g}_{Tf.MakeValidIdentifier(name)}';shape=None
  if typ==0:
   # MuJoCo planes are unbounded; use a large finite floor for this room.
   shape=UsdGeom.Cube.Define(s,path);shape.CreateSizeAttr(2.);UsdGeom.Xformable(shape).AddScaleOp().Set(Gf.Vec3f(50,50,.05))
  elif typ==2:shape=UsdGeom.Sphere.Define(s,path);shape.CreateRadiusAttr(float(sz[0]))
  elif typ in (3,5):
   shape=(UsdGeom.Capsule if typ==3 else UsdGeom.Cylinder).Define(s,path);shape.CreateRadiusAttr(float(sz[0]));shape.CreateHeightAttr(float(2*sz[1]));shape.CreateAxisAttr('Z')
  elif typ==6:shape=UsdGeom.Cube.Define(s,path);shape.CreateSizeAttr(2.);UsdGeom.Xformable(shape).AddScaleOp().Set(vec(sz))
  elif typ==7:
   mid=int(x['geom_dataid'][g]);va=int(x['mesh_vertadr'][mid]);nv=int(x['mesh_vertnum'][mid]);fa=int(x['mesh_faceadr'][mid]);nf=int(x['mesh_facenum'][mid]);shape=UsdGeom.Mesh.Define(s,path);shape.CreatePointsAttr([vec(v) for v in x['mesh_vert'][va:va+nv]]);shape.CreateFaceVertexCountsAttr([3]*nf);shape.CreateFaceVertexIndicesAttr(x['mesh_face'][fa:fa+nf].reshape(-1).tolist());shape.CreateSubdivisionSchemeAttr('none')
  elif typ==4:
   shape=UsdGeom.Sphere.Define(s,path);shape.CreateRadiusAttr(1.);UsdGeom.Xformable(shape).AddScaleOp().Set(vec(sz))
  else:continue
  pos=x['geom_pos'][g].copy()
  if typ==0:pos[2]-=.05
  # Scale must follow translation/orientation in USD's op stack.
  xf=UsdGeom.Xformable(shape);existing=xf.GetOrderedXformOps();xf.ClearXformOpOrder();transform(shape,pos,x['geom_quat'][g]);xf.SetXformOpOrder(xf.GetOrderedXformOps()+existing)
  shape.CreateDisplayColorAttr([vec(x['geom_rgba'][g,:3])]);shape.CreateDisplayOpacityAttr([float(x['geom_rgba'][g,3])])
  if collision:
   UsdPhysics.CollisionAPI.Apply(shape.GetPrim())
   if typ==7:UsdPhysics.MeshCollisionAPI.Apply(shape.GetPrim()).CreateApproximationAttr('convexHull' if dynamic.get(b,False) else 'none')
   mp=f'/H01/Materials/friction_{g}';material=UsdShade.Material.Define(s,mp);api=UsdPhysics.MaterialAPI.Apply(material.GetPrim());fr=float(x['geom_friction'][g,0]);api.CreateStaticFrictionAttr(fr);api.CreateDynamicFrictionAttr(fr);api.CreateRestitutionAttr(0.);UsdShade.MaterialBindingAPI.Apply(shape.GetPrim()).Bind(material,materialPurpose='physics')
  geom_count+=1
 joints=[]
 for b in range(1,len(x['names']['body'])):
  if not dynamic[b]:continue
  adr=int(x['body_jntadr'][b]);nj=int(x['body_jntnum'][b]);parent=int(x['body_parentid'][b]);isrobot=x['names']['body'][b].startswith('g1_')
  if nj and int(x['jnt_type'][adr])==0:continue
  if nj>1:raise ValueError('Multiple joints per body require explicit conversion')
  name=x['names']['joint'][adr] if nj else x['names']['body'][b]+'_fixed';jp=('/H01/Robot/Joints/' if isrobot else '/H01/Joints/')+name
  j=(UsdPhysics.RevoluteJoint if nj and int(x['jnt_type'][adr])==3 else UsdPhysics.PrismaticJoint if nj and int(x['jnt_type'][adr])==2 else UsdPhysics.FixedJoint).Define(s,jp)
  wp=mat(x['xpos'][b],x['xquat'][b]);pp=mat(x['xpos'][parent],x['xquat'][parent]);anchor=wp.Transform(Gf.Vec3d(*map(float,x['jnt_pos'][adr]))) if nj else Gf.Vec3d(*map(float,x['xpos'][b]));rotation=wp.ExtractRotationQuat()*frame(x['jnt_axis'][adr]) if nj else wp.ExtractRotationQuat()
  if dynamic.get(parent,False):j.CreateBody0Rel().SetTargets([paths[parent]])
  else:pp=Gf.Matrix4d(1)
  j.CreateBody1Rel().SetTargets([paths[b]]);j.CreateLocalPos0Attr(vec(pp.GetInverse().Transform(anchor)));j.CreateLocalPos1Attr(vec(wp.GetInverse().Transform(anchor)));j.CreateLocalRot0Attr(Gf.Quatf(pp.ExtractRotationQuat().GetInverse()*rotation));j.CreateLocalRot1Attr(Gf.Quatf(wp.ExtractRotationQuat().GetInverse()*rotation));j.CreateCollisionEnabledAttr(False)
  if nj:
   j.CreateAxisAttr('X');qi=int(x['jnt_qposadr'][adr]);di=int(x['jnt_dofadr'][adr]);offset=float(x['qpos'][qi]);factor=180/np.pi if int(x['jnt_type'][adr])==3 else 1.
   if x['jnt_limited'][adr]:j.CreateLowerLimitAttr(float((x['jnt_range'][adr,0]-offset)*factor));j.CreateUpperLimitAttr(float((x['jnt_range'][adr,1]-offset)*factor))
   # External effort control supplies motor torques; no implicit PD drive.
   row={'name':name,'usd_path':jp,'mujoco_joint_id':adr,'qpos_index':qi,'qvel_index':di,'initial_qpos_offset':offset,'usd_position_unit':'degree' if factor!=1 else 'meter','damping':float(x['dof_damping'][di]),'frictionloss':float(x['dof_frictionloss'][di]),'armature':float(x['dof_armature'][di])};joints.append(row)
 cameras=[]
 for c,name in enumerate(x['names']['camera']):
  b=int(x['cam_bodyid'][c]);path=paths[b]+'/Cameras/'+name;cam=UsdGeom.Camera.Define(s,path);transform(cam,x['cam_pos'][c],x['cam_quat'][c]);cam.CreateProjectionAttr('perspective');cam.CreateVerticalApertureAttr(20.955);cam.CreateHorizontalApertureAttr(20.955*640/480);cam.CreateFocalLengthAttr(float(20.955/(2*np.tan(np.radians(x['cam_fovy'][c])/2))));cam.CreateClippingRangeAttr(Gf.Vec2f(.01,100.));cameras.append({'name':name,'path':path,'body':x['names']['body'][b],'fovy':float(x['cam_fovy'][c]),'local_position':x['cam_pos'][c].tolist(),'local_quaternion_wxyz':x['cam_quat'][c].tolist(),'world_position':x['cam_xpos'][c].tolist(),'world_rotation':x['cam_xmat'][c].tolist()})
 if parity:
  for prim in s.Traverse():
   if prim.HasAPI(UsdPhysics.CollisionAPI):
    prim.AddAppliedSchema('PhysxCollisionAPI')
    prim.CreateAttribute('physxCollision:contactOffset',Sdf.ValueTypeNames.Float).Set(.0005)
    prim.CreateAttribute('physxCollision:restOffset',Sdf.ValueTypeNames.Float).Set(0.)
   if prim.HasAPI(UsdPhysics.MaterialAPI):
    prim.AddAppliedSchema('PhysxMaterialAPI')
    prim.CreateAttribute('physxMaterial:frictionCombineMode',Sdf.ValueTypeNames.Token).Set('max')
    prim.CreateAttribute('physxMaterial:restitutionCombineMode',Sdf.ValueTypeNames.Token).Set('max')
  filtered=set()
  for sig in x['exclude_signature']:
   sig=int(sig);a,b=sig>>16,sig&65535
   if a in paths and b in paths:filtered.add(tuple(sorted((a,b))))
  for b,name in enumerate(x['names']['body']):
   a=int(x['body_parentid'][b])
   if name.startswith('g1_') and a>0 and x['names']['body'][a].startswith('g1_'):filtered.add(tuple(sorted((a,b))))
  for a,b in sorted(filtered):
   UsdPhysics.FilteredPairsAPI.Apply(s.GetPrimAtPath(paths[a])).CreateFilteredPairsRel().AddTarget(paths[b])
 s.GetRootLayer().Save()
 metadata={'parity':{'enabled':parity,'contact_offset_m':.0005 if parity else None,'rest_offset_m':0. if parity else None,'friction_combine':'max' if parity else 'default','filtered_body_pairs':len(filtered) if parity else 0},'source':x['source'],'template':'/H01','robot_root':'/H01/Robot/g1_pelvis','robot_container':'/H01/Robot','carton':paths[x['names']['body'].index('H_carton')],'joints':joints,'cameras':cameras,'body_paths':paths,'body_names':x['names']['body'],'initial_body_positions':x['xpos'].tolist(),'initial_body_quaternions_wxyz':x['xquat'].tolist(),'robot_links':robot,'geom_count':geom_count,'initial_qpos':x['qpos'].tolist(),'initial_qvel':x['qvel'].tolist(),'actuator_names':x['names']['actuator'],'actuator_joint_ids':x['actuator_trnid'][:,0].tolist(),'actuator_gainprm':x['actuator_gainprm'].tolist(),'actuator_biasprm':x['actuator_biasprm'].tolist(),'actuator_forcerange':x['actuator_forcerange'].tolist(),'caveats':['Externally driven PhysX experiment; no MuJoCo equivalence claim.','Joint USD coordinate zero is initial MJ qpos; add initial_qpos_offset when comparing. USD angular limits are degrees; PhysX tensor angular positions are radians.','Implicit drives omitted: external effort controller must reproduce actuator gain/bias and passive damping/friction/armature as appropriate.','Dynamic mesh colliders approximated by convex hull; static triangle meshes retained. MuJoCo contact filters and solver parameters not reproduced.','MuJoCo contact torsional/rolling friction and full collision filtering not reproduced.','Fixed child links retain independent bodies with fixed joints; PhysX may merge fixed links.']}
 out.with_suffix('.json').write_text(json.dumps(metadata,indent=2));print(json.dumps({'usd':str(out),'metadata':str(out.with_suffix('.json')),'geometries':geom_count,'joints':len(joints),'robot_links':len(robot),'cameras':len(cameras)}))

def main():
 p=argparse.ArgumentParser();p.add_argument('--model',type=Path,default=Path('/home/eai/HumanoidDojo-runtime/preflight/scenes/H01/model.mjb'));p.add_argument('--initial',type=Path,default=Path('/home/eai/HumanoidDojo-runtime/preflight/scenes/H01/initial-00.npz'));p.add_argument('--out',type=Path,default=Path('/home/eai/HumanoidDojo-runtime/isaaclab-h01/h01.usda'));p.add_argument('--author-python',default='/home/eai/Documents/cbc/terrain-grounded-imagination/.venv-isaaclab/bin/python');p.add_argument('--include-visuals',action='store_true');p.add_argument('--parity',action='store_true');p.add_argument('--author-pickle',type=Path);a=p.parse_args()
 if a.author_pickle:author(pickle.loads(a.author_pickle.read_bytes()),a.out,a.include_visuals,a.parity);return
 x=extract(a.model,a.initial);a.out.parent.mkdir(parents=True,exist_ok=True);cache=a.out.with_suffix('.export.pkl');cache.write_bytes(pickle.dumps(x));cmd=[a.author_python,__file__,'--author-pickle',str(cache),'--out',str(a.out)]
 if a.include_visuals:cmd.append('--include-visuals')
 if a.parity:cmd.append('--parity')
 subprocess.run(cmd,check=True)
if __name__=='__main__':main()
