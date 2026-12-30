'use strict';
const $ = id => document.getElementById(id);
const state = {runs:[],hosts:[],sync:null,catalog:null,suite:'',selected:null,importRuns:null,cohorts:new Map(),checked:new Set(),evalHosts:[]};
const sceneNames = {H:'Apartment',O:'Office',R:'Retail',I:'Industry',Apartment:'Apartment',Office:'Office',Retail:'Retail',Industry:'Industry'};
function el(tag,cls,text){const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined)n.textContent=String(text);return n;}
function clear(n){n.replaceChildren();}
function present(v){return v!==null&&v!==undefined&&v!=='';}
function display(v){if(!present(v))return '—';return typeof v==='object'?JSON.stringify(v):String(v);}
function number(v,d=1){return typeof v==='number'&&Number.isFinite(v)?v.toLocaleString('zh-CN',{maximumFractionDigits:d}):'—';}
function pct(v){return `${number(v*100,1)}%`;}
function date(v){if(!v)return '—';const dt=new Date(v);return Number.isNaN(+dt)?display(v):dt.toLocaleString('zh-CN',{hour12:false});}
function short(v,n=36){v=display(v);return v.length>n?v.slice(0,n-1)+'…':v;}
function suite(r){return display(r.suite)==='—'?'未标记':display(r.suite);}
function taskName(r){const entry=(state.catalog?.tasks||[]).find(t=>String(t.suite).toLowerCase()===String(r.suite).toLowerCase()&&String(t.task_id||t.id)===String(r.task));return entry?.name?`${display(r.task)} · ${entry.name}`:display(r.task);}
function topology(v){return ({'local-policy-direct-socket':'本机策略 · 直连 socket','remote-policy':'远端策略服务','split-renderer-inference':'渲染 / 推理分离'})[v]||display(v);}
function scene(r){return sceneNames[r.scene]||display(r.scene);}
function success(r){return typeof r.success==='boolean'?r.success:null;}
function status(r){const ok=success(r);if(ok===true)return ['成功','success'];if(ok===false)return ['失败','failure'];if(/error|crash|timeout/i.test(r.status||''))return ['运行错误','failure'];return ['待判定','pending'];}
function badge(r){const [t,c]=status(r);return el('span','status '+c,t);}
function notice(message,error=false){$('notice').textContent=message;$('notice').className='notice'+(error?' error':'');$('notice').hidden=!message;}
async function request(url,options){const response=await fetch(url,options);let body;try{body=await response.json();}catch{throw new Error(`服务返回无效数据（${response.status}）`);}if(!response.ok)throw Object.assign(new Error(body.error||body.message||`请求失败（${response.status}）`),{httpStatus:response.status});return body;}
function fillSelect(id,values,placeholder){const s=$(id),old=s.value;clear(s);s.append(new Option(placeholder,''));for(const [v,label] of values)s.append(new Option(label,v));if([...s.options].some(o=>o.value===old))s.value=old;}
function unique(runs,key){return [...new Set(runs.map(key).filter(present))].sort((a,b)=>String(a).localeCompare(String(b),'zh-CN'));}
function selectValues(id,values,placeholder){fillSelect(id,values.map(v=>[String(v),String(v)]),placeholder);}
function updateFilters(){const base=state.runs.filter(r=>!state.suite||suite(r).toLowerCase()===state.suite.toLowerCase());const scenes=unique(base,r=>r.scene);fillSelect('scene-filter',scenes.map(v=>[String(v),sceneNames[v]||String(v)]),'全部场景');selectValues('task-filter',unique(base,r=>r.task),'全部任务');selectValues('model-filter',unique(base,r=>r.model),'全部模型');selectValues('host-filter',[...new Set(base.flatMap(r=>[r.host,r.renderer_host,r.inference_host]).filter(present))].sort(),'全部主机');}
function filtered(){const q=$('search').value.trim().toLowerCase();return state.runs.filter(r=>(!state.suite||suite(r).toLowerCase()===state.suite.toLowerCase())&&(!$('scene-filter').value||String(r.scene)===$('scene-filter').value)&&(!$('task-filter').value||String(r.task)===$('task-filter').value)&&(!$('model-filter').value||String(r.model)===$('model-filter').value)&&(!$('host-filter').value||[r.host,r.renderer_host,r.inference_host].some(v=>String(v)===$('host-filter').value))&&(!$('outcome-filter').value||status(r)[1]===$('outcome-filter').value)&&(!$('video-filter').value||($('video-filter').value==='has'?(r.videos||[]).length>0:$('video-filter').value==='ready'?(r.videos||[]).some(v=>v.available):!(r.videos||[]).length))&&(!q||[r.id,r.run_key,r.task,r.note,r.model_version,r.model,r.source_path].some(v=>String(v||'').toLowerCase().includes(q))));}
function versionLabels(runs){return unique(runs,r=>r.model_version).join(' / ');}
function appendVersion(node,runs){const label=versionLabels(runs);if(label)node.append(el('small','model-version','版本备注：'+label));}
function cell(parent,primary,secondary,cls){const td=el('td');if(cls)td.append(el('span',cls,primary));else td.append(el('strong',null,primary));if(present(secondary))td.append(el('small',null,secondary));parent.append(td);return td;}
function renderRuns(){const runs=filtered();$('result-count').textContent=runs.length;const rows=$('run-rows');clear(rows);$('empty-state').hidden=runs.length>0;for(const r of runs){const tr=el('tr');tr.tabIndex=0;tr.setAttribute('role','button');tr.setAttribute('aria-label',`查看 ${display(r.task)} ${display(r.id)} 运行详情`);tr.addEventListener('click',()=>showRun(r));tr.addEventListener('keydown',e=>{if(e.target===tr&&(e.key==='Enter'||e.key===' ')){e.preventDefault();showRun(r);}});const choose=el('td','selection-cell'),checkbox=el('input');checkbox.type='checkbox';checkbox.checked=state.checked.has(r.id);checkbox.setAttribute('aria-label','选择运行 '+display(r.id));checkbox.addEventListener('click',e=>e.stopPropagation());checkbox.addEventListener('change',()=>{if(checkbox.checked)state.checked.add(r.id);else state.checked.delete(r.id);updateSelection();});choose.append(checkbox);tr.append(choose);cell(tr,taskName(r),short(r.run_key||r.id,52));cell(tr,display(r.model),present(r.checkpoint)?short(r.checkpoint,22):'检查点未记录','model-tag');appendVersion(tr.lastChild,[r]);cell(tr,suite(r)+' / '+scene(r),r.variant);const td=el('td');td.append(badge(r));tr.append(td);cell(tr,number(r.ps,3),typeof r.ps==='number'?'单次运行':'未提供');cell(tr,typeof r.wall_seconds==='number'?number(r.wall_seconds)+' s':'—',typeof r.policy_calls==='number'?`${number(r.policy_calls,0)} 次策略调用`:'');cell(tr,short(r.host,20),short(r.topology?topology(r.topology):[r.renderer_host,r.inference_host].filter(present).join(' → '),28));tr.append(el('td',null,'↗'));rows.append(tr);}updateSelection();}
function renderStats(){const runs=state.runs,judged=runs.filter(r=>success(r)!==null).length;$('stat-runs').textContent=number(runs.length,0);$('stat-run-sub').textContent=`${unique(runs,r=>r.task).length} 个任务 · ${unique(runs,r=>r.suite).length} 个评测套件`;$('stat-judged').textContent=`${judged} / ${runs.length-judged}`;$('stat-models').textContent=`${unique(runs,r=>r.model).length} / ${hostList().length}`;const sy=state.sync;const at=Array.isArray(sy)?sy[0]?.imported_at:typeof sy==='string'?sy:(sy?.updated_at||sy?.last_sync||sy?.last_synced_at||sy?.synced_at||sy?.at);$('stat-sync').textContent=at?date(at):'已加载';$('sync-sidebar').textContent=at?date(at):`${runs.length} 条运行记录`;$('stat-sync-sub').textContent=typeof sy?.message==='string'?sy.message:'仅展示已收集的数据';}
function policySeedLabel(value){return value==='reference_master_seed'?'参考策略种子':'策略种子模式未记录';}
function initializationDisplay(value,seedMode){const labels={official_frozen_slots:'官方冻结初始状态',fresh_spatial_randomization:'自由测试 · 重新随机初始化'};return labels[value]?`${labels[value]}（${value}）${value==='official_frozen_slots'?' · '+policySeedLabel(seedMode):''}`:display(value);}
function cohortFields(r){return {commit:r.commit??'',suite:r.suite,scene:r.scene,variant:r.variant??'',task:r.task,protocol:r.protocol,observer_revision:r.observer_revision,initialization:r.initialization,policy_seed_mode:r.evidence?.policy_seed_mode??'',max_sim_seconds:r.max_sim_seconds,scope:r.run_scope??r.evaluation_scope??r.mode??r.scope??r.run_type??r.evidence?.score_scope??'',evidence_kind:r.evidence?.kind??'',formal_baseline:r.evidence?.formal_baseline??'',collection_phase:r.evidence?.collection?.phase??'',ruleset:r.evidence?.ruleset??'',rules_sha256:r.evidence?.rules_sha256??''};}
function cohortKey(r){return JSON.stringify(cohortFields(r));}
function eligible(r){return ['suite','scene','task','protocol','observer_revision','initialization','max_sim_seconds'].every(k=>present(r[k]));}
function setupComparison(){const values=unique(state.runs,r=>r.task);selectValues('compare-task',values,'选择一个具体任务');setupCohorts();}
function setupCohorts(){const task=$('compare-task').value;state.cohorts.clear();for(const r of state.runs.filter(r=>String(r.task)===task&&eligible(r))){const k=cohortKey(r);if(!state.cohorts.has(k))state.cohorts.set(k,[]);state.cohorts.get(k).push(r);}const opts=[...state.cohorts].map(([k,runs],i)=>{const r=runs[0],f=cohortFields(r);return [k,`${suite(r)} / ${scene(r)}${r.variant?' / '+r.variant:''} · ${display(r.protocol)} · ${initializationDisplay(r.initialization,r.evidence?.policy_seed_mode)} · ${display(r.max_sim_seconds)}s · ${runs.length} 次${f.scope?' · '+display(f.scope):''}`];});fillSelect('compare-cohort',opts,task?(opts.length?'选择实验条件组':'没有条件完整的可比记录'):'请先选择任务');$('compare-cohort').disabled=!opts.length;if(opts.length===1)$('compare-cohort').value=opts[0][0];renderCompare();}
function mean(runs,k){const vals=runs.map(r=>r[k]).filter(v=>typeof v==='number'&&Number.isFinite(v));return vals.length?{value:vals.reduce((a,b)=>a+b,0)/vals.length,n:vals.length,min:Math.min(...vals),max:Math.max(...vals)}:null;}
function metricLine(card,label,value){const p=el('div','metric-line');p.append(el('span',null,label),el('b',null,value));card.append(p);}
function renderCompare(){const node=$('compare-content');clear(node);const runs=state.cohorts.get($('compare-cohort').value);if(!runs){node.className='compare-empty';node.textContent=$('compare-task').value?'选择完整的实验条件组。条件缺失的记录可在运行详情中查看，但不参与汇总。':'选择任务与条件组，查看已判定成功率、PS 范围和运行效率。';$('cohort-description').textContent='同组要求：套件、场景、变体、任务、协议、仿真时限、观察版本与初始化条件全部一致；记录中的 native / smoke / diagnostic 范围也必须一致。';return;}node.className='compare-grid';const c=cohortFields(runs[0]);$('cohort-description').textContent=`协议 ${display(c.protocol)} · 观察版本 ${display(c.observer_revision)} · 初始化 ${initializationDisplay(c.initialization,c.policy_seed_mode)} · 仿真时限 ${display(c.max_sim_seconds)}s${c.scope?' · 范围 '+display(c.scope):''}`;const groups=new Map();for(const r of runs){const key=JSON.stringify([r.model,r.checkpoint??null,r.host??null,r.renderer_host??null,r.inference_host??null,r.topology??null]);if(!groups.has(key))groups.set(key,[]);groups.get(key).push(r);}for(const list of groups.values()){const r=list[0],card=el('article','compare-card');card.append(el('h3',null,display(r.model)));const ck=el('div','metric-line',`检查点：${display(r.checkpoint)}`);ck.style.overflowWrap='anywhere';card.append(ck);appendVersion(card,list);const judged=list.filter(r=>success(r)!==null),passed=judged.filter(r=>success(r)===true).length;const rate=judged.length?passed/judged.length:null;const v=el('div','sr-value',rate!==null?pct(rate):'—');v.append(el('small',null,`${passed} / ${judged.length} 已判定`));card.append(v);const bar=el('div','sr-bar'),fill=el('span');fill.style.width=rate!==null?(rate*100)+'%':'0%';bar.append(fill);card.append(bar);metricLine(card,'总运行 / 待判定',`${list.length} / ${list.length-judged.length}`);metricLine(card,'运行错误',String(list.filter(r=>success(r)===null&&/error|crash|timeout/i.test(r.status||'')).length));const ps=mean(list,'ps');metricLine(card,'PS 均值',ps?`${number(ps.value,3)}（n=${ps.n}）`:'—');metricLine(card,'PS 范围',ps?`${number(ps.min,3)} – ${number(ps.max,3)}`:'—');for(const [key,label,unit] of [['wall_seconds','平均墙钟耗时','s'],['client_p50_ms','平均客户端 P50','ms'],['client_p95_ms','平均客户端 P95','ms']]){const m=mean(list,key);metricLine(card,label,m?`${number(m.value)} ${unit} · n=${m.n}`:'—');}const calls=list.filter(r=>typeof r.policy_calls==='number'&&typeof r.wall_seconds==='number'&&r.wall_seconds>0);const throughput=calls.length?calls.reduce((s,r)=>s+r.policy_calls,0)/calls.reduce((s,r)=>s+r.wall_seconds,0):null;metricLine(card,'策略调用 / 墙钟秒',throughput!==null?`${number(throughput,2)} · n=${calls.length}`:'—');const simulated=list.filter(r=>typeof r.sim_seconds==='number'&&typeof r.wall_seconds==='number'&&r.wall_seconds>0);const simRate=simulated.length?simulated.reduce((s,r)=>s+r.sim_seconds,0)/simulated.reduce((s,r)=>s+r.wall_seconds,0):null;metricLine(card,'模拟秒 / 墙钟秒',simRate!==null?`${number(simRate,2)} · n=${simulated.length}`:'—');card.append(el('div','topology',`运行 ${display(r.host)} · 渲染 ${display(r.renderer_host)} → 推理 ${display(r.inference_host)}${r.topology?' · '+display(r.topology):''}`));node.append(card);}}
function hostList(){const map=new Map();const hs=Array.isArray(state.hosts)?state.hosts:Object.entries(state.hosts||{}).map(([id,v])=>({id,...(typeof v==='object'?v:{name:v})}));for(const h of hs){const obj=typeof h==='string'?{id:h}:h;map.set(String(obj.id||obj.name||obj.host||obj.hostname),obj);}for(const r of state.runs)for(const id of [r.host,r.renderer_host,r.inference_host].filter(present))if(!map.has(String(id)))map.set(String(id),{id});return [...map].map(([id,h])=>({id,...h}));}
function renderHosts(){const hosts=hostList(),box=$('host-cards');clear(box);$('host-count').textContent=hosts.length+' 台主机';if(!hosts.length){box.append(el('div','host-empty','暂无主机信息。导入结果或同步主机清单后会在此显示。'));return;}for(const h of hosts){const id=h.id||h.name||h.host||h.hostname,records=state.runs.filter(r=>[r.host,r.renderer_host,r.inference_host].includes(id));const card=el('article','host-card'),title=el('h3');title.append(el('i','dot teal'),el('span',null,id));card.append(title);card.append(el('p',null,display(h.gpu||h.gpu_name||h.hardware||h.description)==='—'?'硬件信息未记录':display(h.gpu||h.gpu_name||h.hardware||h.description)));card.append(el('p',null,`${records.length} 次关联运行 · ${records.filter(r=>r.renderer_host===id).length} 次渲染 · ${records.filter(r=>r.inference_host===id).length} 次推理`));const tops=unique(records,r=>r.topology||[r.renderer_host,r.inference_host].filter(present).join(' → '));card.append(el('div','topology',tops.length?tops.join(' / '):'拓扑未记录'));box.append(card);}}
function field(dl,label,value,wide=false){const item=el('div',wide?'wide':null);item.append(el('dt',null,label),el('dd',null,display(value)));dl.append(item);}
function detailSection(root,title){const sec=el('section','detail-section');sec.append(el('h3',null,title));root.append(sec);return sec;}
function showRun(r){state.selected=r;const root=$('detail-content');clear(root);root.append(badge(r),el('h2',null,taskName(r)),el('div','detail-subtitle',`${suite(r)} / ${scene(r)}${r.variant?' / '+r.variant:''} · ${display(r.id||r.run_key)}`));const metrics=el('div','detail-metrics');for(const [label,value] of [['PS',number(r.ps,3)],['墙钟耗时',typeof r.wall_seconds==='number'?number(r.wall_seconds)+' s':'—'],['仿真时间',typeof r.sim_seconds==='number'?number(r.sim_seconds)+' s':'—'],['策略调用',number(r.policy_calls,0)]]){const c=el('div');c.append(el('span',null,label),el('strong',null,value));metrics.append(c);}root.append(metrics);renderVideos(root,r);const sections=[['实验条件',[['模型',r.model],['模型版本备注',r.model_version],['检查点',r.checkpoint],['套件 / 变体',`${suite(r)} / ${display(r.variant)}`],['协议',r.protocol],['观察版本',r.observer_revision],['初始化',initializationDisplay(r.initialization,r.evidence?.policy_seed_mode)],['随机种子',r.seed],['最大仿真时间',r.max_sim_seconds],['运行范围',r.run_scope??r.evaluation_scope??r.mode??r.scope??r.run_type],['代码提交',r.commit]]],['性能与执行拓扑',[['主机',r.host],['拓扑',topology(r.topology)],['渲染主机',r.renderer_host],['推理主机',r.inference_host],['客户端 P50 / P95',`${number(r.client_p50_ms)} / ${number(r.client_p95_ms)} ms`],['GPU 峰值',typeof r.gpu_peak_mib==='number'?number(r.gpu_peak_mib)+' MiB':null],['策略吞吐量',typeof r.policy_calls==='number'&&r.wall_seconds>0?number(r.policy_calls/r.wall_seconds,2)+' 次 / 墙钟秒':null],['原始状态 / 判定',`${display(r.status)} / ${display(r.verdict)}`]]],['来源与溯源',[['运行 ID',r.id],['运行键',r.run_key],['开始时间',date(r.started_at)],['来源路径',r.source_path,true]]]];for(const [title,fields] of sections){const sec=detailSection(root,title),dl=el('dl','detail-fields');fields.forEach(([k,v,w])=>field(dl,k,v,w));sec.append(dl);}const ph=detailSection(root,'执行阶段');if(r.phases&&(Array.isArray(r.phases)?r.phases.length:Object.keys(r.phases).length)){const ul=el('ul','phase-list');const entries=Array.isArray(r.phases)?r.phases:Object.entries(r.phases).map(([name,data])=>({name,...(typeof data==='object'?data:{value:data})}));for(const p of entries){const li=el('li');if(typeof p==='string')li.textContent=p;else{li.append(el('strong',null,`${display(p.id)}${p.name?' · '+p.name:''}`),el('span',null,` ${p.complete===true?'已完成':p.complete===false?'未完成':'待判定'} · 分数 ${number(p.score,3)}`));}ul.append(li);}ph.append(ul);}else ph.append(el('p','detail-subtitle','尚未收集阶段数据。'));const ev=detailSection(root,'判定证据');if(r.evidence&&(Array.isArray(r.evidence)?r.evidence.length:Object.keys(r.evidence).length)){const evidence=r.evidence;const dl=el('dl','detail-fields');for(const [key,label] of [['kind','证据类型'],['score_scope','评分范围'],['formal_baseline','正式基线'],['formal_denominator','正式分母'],['trajectory_complete','轨迹完整'],['independent_replay_matches_online','独立回放一致'],['scorer_task','评分任务'],['ruleset','评分规则'],['score_warning','评分警告']])if(present(evidence[key]))field(dl,label,evidence[key]);if(present(evidence.frozen_slot))field(dl,'冻结初始状态 slot',Number.isInteger(evidence.frozen_slot)&&evidence.frozen_slot>=0&&evidence.frozen_slot<=19?String(evidence.frozen_slot).padStart(2,'0'):evidence.frozen_slot);if(present(evidence.initial_state_sha256))field(dl,'初始状态 SHA-256',evidence.initial_state_sha256,true);if(Array.isArray(evidence.files))field(dl,'来源文件',evidence.files.length+' 个');ev.append(dl);const details=el('details','raw-evidence');details.append(el('summary',null,'完整证据 JSON'),el('pre',null,JSON.stringify(evidence,null,2)));ev.append(details);}else ev.append(el('p','detail-subtitle','暂无判定证据；待判定状态不会被视为失败。'));$('run-note').value=r.note||'';$('note-status').textContent=r.note_updated_at?'上次保存 '+date(r.note_updated_at):'备注保存在本地工作台';$('note-save').disabled=false;$('detail-dialog').showModal();}
function renderVideos(root,r){
const sec=detailSection(root,'运行视频');
const [outcome]=status(r);sec.append(el('p','detail-subtitle',`本次运行：${outcome}。仅在点击后加载或拉取视频。`));
const videos=Array.isArray(r.videos)?r.videos:[];
if(!videos.length){sec.append(el('p','detail-subtitle','暂无视频源。可在主机结果中配置成功或失败运行的视频后重新同步。'));return;}
videos.forEach((v,index)=>{
const item=el('div','video-item'),row=el('div','video-row');
row.append(el('span',null,display(v.label==='replay'?'运行回放':v.label|| (v.kind==='replay'?'运行回放':v.kind)||`视频 ${index+1}`)));
const button=el('button','button small',v.available?'播放视频':v.can_pull?'拉取视频':'视频不可用');button.type='button';button.disabled=!v.available&&!v.can_pull;
const message=el('p','detail-subtitle',v.available?'视频已就绪':v.can_pull?'视频可按需拉取，不会自动下载。':'未配置可访问的视频源。');
row.append(button);item.append(row,message);sec.append(item);
button.addEventListener('click',async()=>{
button.disabled=true;message.textContent=v.available?'正在加载视频…':'正在拉取视频…';
try{
if(!v.available){await request('/api/runs/'+encodeURIComponent(r.id)+'/videos/'+index+'/pull',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});v.available=true;}
const video=el('video','run-video');video.controls=true;video.preload='metadata';video.src='/api/runs/'+encodeURIComponent(r.id)+'/videos/'+index;
video.addEventListener('loadedmetadata',()=>{message.textContent='视频已加载，可点击播放。';});video.addEventListener('error',()=>{message.textContent='视频加载失败，请检查源文件或浏览器格式支持。';button.disabled=false;button.textContent='重新加载';video.remove();});
item.append(video);button.hidden=true;video.addEventListener('error',()=>{button.hidden=false;});
}catch(err){message.textContent='视频拉取失败：'+err.message;button.disabled=false;}
});
});
}
// Keep the observed evidence and the controlled ranking as separate summaries.
function stableValue(v){if(Array.isArray(v))return v.map(stableValue);if(v&&typeof v==='object')return Object.fromEntries(Object.keys(v).sort().map(k=>[k,stableValue(v[k])]));return v;}
function modelKey(r){return JSON.stringify([r.model??null,r.checkpoint??null]);}
function rankingFields(r){const f=cohortFields(r);delete f.task;f.benchmark_fingerprint=r.benchmark_fingerprint??r.evidence?.benchmark_fingerprint??'';return stableValue(f);}
function rankingKey(r){return JSON.stringify(rankingFields(r));}
function known(v){return present(v)&&!['unknown','n/a','未记录','未知','null'].includes(String(v).toLowerCase());}
function rankingEligible(r){const f=rankingFields(r),version=known(f.commit)||known(f.rules_sha256)||known(r.benchmark_fingerprint)||known(r.evidence?.benchmark_fingerprint);return version&&(!present(f.variant)||known(f.variant))&& ['model','checkpoint','task'].every(k=>known(r[k]))&&['suite','scene','protocol','observer_revision','initialization','max_sim_seconds','scope'].every(k=>known(f[k]));}
function grouped(runs,key){const groups=new Map();for(const r of runs){const k=key(r);if(!groups.has(k))groups.set(k,[]);groups.get(k).push(r);}return groups;}
function counts(runs){const judged=runs.filter(r=>success(r)!==null),passed=judged.filter(r=>success(r)===true).length;return {passed,judged:judged.length,total:runs.length,rate:judged.length?passed/judged.length:null,tasks:new Set(judged.filter(r=>known(r.task)).map(r=>String(r.task)))};}
function suiteTaskCount(name){return new Set((state.catalog?.tasks||[]).filter(t=>String(t.suite).toLowerCase()===name.toLowerCase()).map(t=>String(t.task_id||t.id))).size;}
function configLabel(r){const f=rankingFields(r);return `${suite(r)} / ${scene(r)} · ${display(f.protocol)} · ${initializationDisplay(f.initialization,f.policy_seed_mode)} · ${present(f.max_sim_seconds)?display(f.max_sim_seconds)+'s':'时限未记录'} · ${present(f.variant)?display(f.variant):'基础变体'} · ${display(f.scope)} · commit ${short(f.commit,12)}`;}
function controlledSummary(runs){const models=[...grouped(runs,modelKey).values()],judgedModels=models.filter(list=>counts(list).judged>0);const allTasks=new Set(runs.filter(r=>known(r.task)).map(r=>String(r.task)));const common=judgedModels.length?[...counts(judgedModels[0]).tasks].filter(task=>judgedModels.every(list=>counts(list).tasks.has(task))):[];const rows=models.map(list=>{const allCounts=counts(list),tasks=allCounts.judged?common.map(task=>({task,...counts(list.filter(r=>String(r.task)===task))})):[];const selected=list.filter(r=>common.includes(String(r.task)));return {model:list[0],versions:versionLabels(list),tasks,counts:counts(selected),allCounts,coverage:allCounts.tasks.size,rate:tasks.length?tasks.reduce((s,t)=>s+t.rate,0)/tasks.length:null};});rows.sort((a,b)=>(b.rate??-1)-(a.rate??-1)||display(a.model.model).localeCompare(display(b.model.model)));let rank=0,last=null;rows.forEach((row,i)=>{if(row.rate!==last){rank=i+1;last=row.rate;}row.rank=judgedModels.length>1&&common.length&&row.rate!==null?rank:null;});return {rows,common,allTasks:allTasks.size,judgedModels:judgedModels.length};}
function renderLeaderboard(){const root=$('leader-overview');clear(root);const models=grouped(state.runs,modelKey);$('leader-model-count').textContent=`${models.size} 个模型 / 检查点`;
for(const list of models.values()){const tr=el('tr');cell(tr,display(list[0].model),present(list[0].checkpoint)?short(list[0].checkpoint,18):'检查点未知','model-tag');tr.firstChild.title=display(list[0].checkpoint);appendVersion(tr.firstChild,list);
for(const name of ['Main','Dex','Tac','Real']){const runs=list.filter(r=>suite(r).toLowerCase()===name.toLowerCase()),c=counts(runs),td=el('td');if(!runs.length){td.append(el('strong','unknown-value','—'),el('small',null,'尚无记录'));tr.append(td);continue;}td.append(el('strong',null,`观测 ${c.passed}/${c.judged}`));const total=suiteTaskCount(name);td.append(el('small',null,`已判定 ${c.judged}/${c.total} 次 · 任务覆盖 ${c.tasks.size}/${total||'未知'}`));const groups=grouped(runs,rankingKey);for(const group of groups.values()){const gc=counts(group),p=el('div','observed-rate',`观测 SR ${gc.rate===null?'—':pct(gc.rate)} · ${gc.passed}/${gc.judged} · ${initializationDisplay(group[0].initialization)}${groups.size>1&&present(group[0].max_sim_seconds)?' · '+display(group[0].max_sim_seconds)+'s':''}`);p.title=configLabel(group[0]);td.append(p);}if(groups.size>1)td.append(el('small','mixed-note',`${groups.size} 个条件组 · 不合成 SR`));if(runs.some(r=>!rankingEligible(r)))td.append(el('small','mixed-note','含条件不完整记录'));tr.append(td);}root.append(tr);}
if(!models.size){const tr=el('tr'),td=el('td','leader-empty','暂无结果。拉取主机结果后显示模型与各套件覆盖。');td.colSpan=5;tr.append(td);root.append(tr);}
state.rankGroups=grouped(state.runs.filter(rankingEligible),rankingKey);const opts=[...state.rankGroups].map(([k,runs])=>[k,configLabel(runs[0])]);fillSelect('ranking-group',opts,'选择评测条件组');$('ranking-group').disabled=!opts.length;if(opts.length&&!$('ranking-group').value)$('ranking-group').value=opts[0][0];const excluded=state.runs.filter(r=>!rankingEligible(r)).length;$('ranking-exclusions').textContent=`${state.rankGroups.size} 个完整条件组；${excluded} 条记录因模型、检查点或关键评测条件不完整，未纳入排名（版本依据：代码提交或评测指纹 / 规则哈希）。基础变体使用记录的空变体；其他未知条件不推断。`;renderRanking();}
function renderRanking(){const box=$('ranking-content');clear(box);const runs=state.rankGroups?.get($('ranking-group').value);if(!runs){box.append(el('div','compare-empty','暂无条件完整的排名数据。可在下方运行记录中检查缺失字段。'));$('ranking-description').textContent='';return;}const f=rankingFields(runs[0]),summary=controlledSummary(runs);$('ranking-description').textContent=`观察版本 ${display(f.observer_revision)} · 初始化 ${initializationDisplay(f.initialization,f.policy_seed_mode)} · 变体 ${present(f.variant)?display(f.variant):'基础'} · 范围 ${display(f.scope)} · commit ${display(f.commit)} · ${runs.length} 次运行`;
const statusText=summary.judgedModels===1?'仅一个模型有已判定结果，暂不排名':!summary.common.length?'无共同已判定任务，暂不排名':`${summary.judgedModels} 个已判定模型 · ${summary.common.length} 个共同任务等权排名`;box.append(el('p','ranking-status',statusText));const scroll=el('div','table-scroll'),table=el('table','ranking-table'),head=el('thead'),hr=el('tr');for(const t of ['名次 / 模型','共同任务 SR（等权）','成功 / 已判定','任务覆盖','每任务判定'])hr.append(el('th',null,t));head.append(hr);table.append(head);const body=el('tbody');for(const row of summary.rows){const tr=el('tr');cell(tr,`${row.rank===null?'—':row.rank+' ·'} ${display(row.model.model)}`,short(row.model.checkpoint,18));if(row.versions)tr.lastChild.append(el('small','model-version','版本备注：'+row.versions));cell(tr,row.rate===null?'—':pct(row.rate),!row.allCounts.judged?'尚无已判定结果':summary.judgedModels===1?'单模型观测值':'共同任务等权平均');cell(tr,`${row.counts.passed}/${row.counts.judged}`,`组内全部 ${row.allCounts.passed}/${row.allCounts.judged} · 待判定 ${row.allCounts.total-row.allCounts.judged}`);cell(tr,`${summary.common.length} 个共同 / ${summary.allTasks} 个组内任务`,`模型已判定 ${row.coverage}/${summary.allTasks} · 套件目录 ${suiteTaskCount(suite(row.model))||'未知'}`);cell(tr,row.tasks.length?row.tasks.map(t=>`${t.task}: ${t.passed}/${t.judged}`).join(' · '):'无共同已判定任务');body.append(tr);}table.append(body);scroll.append(table);box.append(scroll);}
function setupPullSources(){fillSelect('pull-source',(state.pullSources||[]).map(s=>[s.id,s.label||s.id]),'全部已配置主机');$('pull-submit').disabled=state.pullActive||!state.pullSources?.length;$('pull-source').disabled=state.pullActive||!state.pullSources?.length;for(const radio of document.querySelectorAll('input[name="pull-mode"]'))radio.disabled=!!state.pullActive;$('pull-config-message').textContent=state.pullSources?.length?`${state.pullSources.length} 个已配置来源；仅显示主机名称，连接与目录保留在本地。`:'尚未配置可拉取来源。请使用主机面板中的「添加主机」配置结果目录与已有 SSH 别名。';}
const pullLabels={queued:'等待开始',running:'正在拉取',completed:'拉取完成',partial:'部分完成',error:'拉取失败'};
function renderPullJob(job){$('pull-status').textContent=pullLabels[job.status]||display(job.status);const box=$('pull-progress');clear(box);if(job.error&&!health.ended)box.append(el('p','pull-error',job.error));const sources=job.sources||job.results||[];for(const source of (Array.isArray(sources)?sources:Object.entries(sources).map(([id,value])=>({id,...value})))){const row=el('article','pull-source-result');row.append(el('strong',null,`${source.label||source.source||source.id||'主机'} · ${pullLabels[source.status]||display(source.status)}`));const resultCount=source.pulled??source.results_count??source.imported??source.runs_imported??source.runs??source.results;const videoCount=source.videos?.pulled??source.videos_count??source.videos_pulled??source.videos;row.append(el('p',null,`结果 ${typeof resultCount==='number'?resultCount:'—'} 条 · 视频 ${typeof videoCount==='number'?videoCount:'—'} 个`));if(typeof source.inserted==='number')row.append(el('p',null,`新增 ${source.inserted} · 更新 ${source.updated??0} · 未变化 ${source.unchanged??0} · 跳过旧记录 ${source.stale??0}`));if(typeof source.videos?.cached==='number')row.append(el('p',null,`已缓存视频 ${source.videos.cached} 个`));if(source.video_error)row.append(el('p','pull-error',source.video_error));if(Array.isArray(source.videos?.errors))for(const error of source.videos.errors)row.append(el('p','pull-error',display(error)));if(source.message)row.append(el('p',null,source.message));if(source.error)row.append(el('p','pull-error',source.error));if(Array.isArray(source.errors))for(const error of source.errors)row.append(el('p','pull-error',typeof error==='string'?error:display(error)));box.append(row);}}
async function pollPull(id){try{const job=await request('/api/pull/'+encodeURIComponent(id));renderPullJob(job);if(['queued','running'].includes(job.status)){state.pullTimer=setTimeout(()=>pollPull(id),1000);return;}state.pullActive=false;setupPullSources();await load();notice(job.status==='completed'?'主机结果已拉取，榜单与记录已更新。':job.status==='partial'?'部分主机已更新；请查看拉取窗口中的未完成项。':'拉取失败，请查看拉取窗口中的原因。',job.status==='error');}catch(error){state.pullActive=false;setupPullSources();$('pull-status').textContent='进度读取失败：'+error.message;const retry=el('button','button small','重新读取进度');retry.addEventListener('click',()=>{state.pullActive=true;setupPullSources();pollPull(id);});$('pull-progress').append(retry);}}
$('ranking-group').addEventListener('change',renderRanking);
$('pull-open').addEventListener('click',()=>{setupPullSources();$('pull-dialog').showModal();});$('pull-close').addEventListener('click',()=>$('pull-dialog').close());
$('pull-form').addEventListener('submit',async event=>{event.preventDefault();if(state.pullActive)return;state.pullActive=true;setupPullSources();$('pull-status').textContent='正在创建拉取任务…';clear($('pull-progress'));try{const job=await request('/api/pull',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source:$('pull-source').value||null,include_videos:document.querySelector('input[name="pull-mode"]:checked').value==='videos'})});renderPullJob(job);pollPull(job.id);}catch(error){state.pullActive=false;setupPullSources();$('pull-status').textContent='无法开始拉取：'+error.message;}});

async function load(){const btn=$('refresh');btn.disabled=true;$('connection').textContent='同步中';try{const data=await request('/api/data');state.runs=Array.isArray(data.runs)?data.runs:[];state.hosts=data.hosts||[];state.sync=data.sync;state.catalog=data.catalog;state.evalHosts=Array.isArray(data.eval_hosts)?data.eval_hosts:[];state.checked=new Set([...state.checked].filter(id=>state.runs.some(r=>r.id===id)));setupEvaluation();state.pullSources=Array.isArray(data.pull_sources)?data.pull_sources:[];setupPullSources();renderLeaderboard();updateFilters();renderRuns();renderStats();setupComparison();renderHosts();$('connection').textContent='已连接';$('connection').className='connection online';notice('');}catch(e){$('connection').textContent='连接失败';$('connection').className='connection error';notice(`数据加载失败：${e.message}。请检查本地服务后点击刷新。`,true);if(!state.runs.length){renderRuns();$('empty-state').querySelector('h3').textContent='暂时无法加载实验';$('empty-state').querySelector('p').textContent='保留当前页面，恢复服务后点击右上角刷新。';}}finally{btn.disabled=false;}}
for(const b of document.querySelectorAll('[data-suite]'))b.addEventListener('click',()=>{setResultsCollapsed(false);state.suite=b.dataset.suite;for(const t of document.querySelectorAll('#suite-tabs button'))t.classList.toggle('selected',t.dataset.suite===state.suite);for(const id of ['scene-filter','task-filter','model-filter','host-filter'])$(id).value='';updateFilters();renderRuns();});
for(const id of ['scene-filter','task-filter','model-filter','host-filter','outcome-filter','video-filter'])$(id).addEventListener('change',renderRuns);$('search').addEventListener('input',renderRuns);$('refresh').addEventListener('click',load);$('reset').addEventListener('click',()=>{for(const id of ['scene-filter','task-filter','model-filter','host-filter','outcome-filter','video-filter','search'])$(id).value='';renderRuns();});$('compare-task').addEventListener('change',setupCohorts);$('compare-cohort').addEventListener('change',renderCompare);$('detail-close').addEventListener('click',()=>$('detail-dialog').close());$('detail-dialog').addEventListener('close',()=>{for(const video of $('detail-dialog').querySelectorAll('video'))video.pause();});$('import-close').addEventListener('click',()=>$('import-dialog').close());
$('note-form').addEventListener('submit',async e=>{e.preventDefault();const r=state.selected;if(!r)return;$('note-save').disabled=true;$('note-status').textContent='正在保存…';try{const note=$('run-note').value;const saved=await request('/api/runs/'+encodeURIComponent(r.id)+'/note',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({note})});r.note=saved.note??saved.run?.note??note;r.note_updated_at=saved.note_updated_at??saved.run?.note_updated_at??null;$('note-status').textContent='已保存'+(r.note_updated_at?' · '+date(r.note_updated_at):'');renderRuns();}catch(err){$('note-status').textContent='保存失败：'+err.message;}finally{$('note-save').disabled=false;}});
$('import-open').addEventListener('click',()=>{$('import-dialog').showModal();});$('import-file').addEventListener('change',async e=>{state.importRuns=null;$('import-submit').disabled=true;$('import-status').textContent='';const file=e.target.files[0];if(!file){$('import-preview').textContent='尚未选择文件';return;}try{if(file.size>50*1024*1024)throw new Error('文件大于 50 MB，请拆分后导入');const data=JSON.parse(await file.text());const runs=Array.isArray(data)?data:data.runs;if(!Array.isArray(runs)||!runs.length)throw new Error('文件中没有非空 runs 数组');if(!runs.every(r=>r&&typeof r==='object'&&!Array.isArray(r)))throw new Error('每条运行必须是 JSON 对象');if(data.schema&&data.schema!=='humanoiddojo-results-v1')throw new Error('不支持的结果包 schema');state.importRuns=runs;$('import-preview').textContent=`${file.name} · ${runs.length} 条记录 · ${unique(runs,r=>r.model).length} 个模型`;$('import-submit').disabled=false;}catch(err){$('import-preview').textContent='无法读取：'+err.message;}});
$('import-submit').addEventListener('click',async()=>{if(!state.importRuns)return;$('import-submit').disabled=true;$('import-status').textContent='正在导入…';try{const result=await request('/api/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({schema:'humanoiddojo-results-v1',runs:state.importRuns})});$('import-status').textContent=result.message||'导入完成';await load();$('import-dialog').close();notice('实验记录已导入，结果已刷新。');}catch(e){$('import-status').textContent='导入失败：'+e.message;$('import-submit').disabled=false;}});
const jsonPost=(url,body)=>request(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
for(const button of document.querySelectorAll('[data-close]'))button.addEventListener('click',()=>$(button.dataset.close).close());
function updateSelection(){const visible=filtered(),selected=visible.filter(r=>state.checked.has(r.id)).length;$('selection-count').textContent=`已选 ${state.checked.size} 条（当前显示 ${selected} 条）`;$('delete-selected').disabled=!state.checked.size;$('select-visible').checked=!!visible.length&&selected===visible.length;$('select-visible').indeterminate=selected>0&&selected<visible.length;$('select-visible').disabled=!visible.length;}
$('select-visible').addEventListener('change',()=>{for(const r of filtered())if($('select-visible').checked)state.checked.add(r.id);else state.checked.delete(r.id);renderRuns();});
$('selection-clear').addEventListener('click',()=>{state.checked.clear();renderRuns();});
function resetDeletePreview(){state.deleteToken=null;$('delete-confirmation').hidden=true;$('delete-ack').checked=false;$('delete-confirm').disabled=true;clear($('delete-preview-content'));$('delete-status').textContent='';$('delete-scope-help').textContent=$('delete-scope').value==='source'?'预览会核对真实来源目录；确认后移入对应主机 .dojo-trash，可恢复，并隐藏工作台记录与指标缓存。无法验证的来源会单独列出。':'仅删除本地工作台记录并保留删除标记；来源文件保留，后续拉取不会重新导入同一记录。';}
function openDelete(ids){state.deleteIds=ids;resetDeletePreview();$('delete-summary').textContent=`准备处理 ${ids.length} 条真实记录。先预览来源，再进行第二次明确确认。`;$('delete-preview').disabled=ids.length>100;$('delete-status').textContent=ids.length>100?'单批最多 100 条，请缩小选择。':'';$('delete-dialog').showModal();}
$('delete-selected').addEventListener('click',()=>openDelete([...state.checked]));$('delete-current').addEventListener('click',()=>{if(state.selected)openDelete([state.selected.id]);});$('delete-scope').addEventListener('change',resetDeletePreview);
$('delete-form').addEventListener('submit',async event=>{event.preventDefault();resetDeletePreview();$('delete-preview').disabled=true;const scope=$('delete-scope').value;$('delete-scope').disabled=true;$('delete-status').textContent='正在核对记录与来源…';try{const preview=await jsonPost('/api/deletions/preview',{ids:state.deleteIds,scope});state.deleteToken=preview.token;const box=$('delete-preview-content');for(const r of preview.records||[]){const item=el('article','operation-record');item.append(el('strong',null,`#${r.id} · ${display(r.host)} · ${display(r.suite)} · ${display(r.run_key)}`),el('p',null,display(r.source_path)),el('p',r.eligible?'':'pull-error',r.eligible?'可处理':r.blocker||'来源不可处理'));box.append(item);}for(const blocker of preview.blockers||[])box.append(el('p','pull-error',`#${blocker.id}：${blocker.error}`));const eligible=(preview.records||[]).filter(r=>r.eligible).length;$('delete-status').textContent=`已预览 ${preview.records?.length||0} 条，可处理 ${eligible} 条。确认令牌 ${preview.expires_in||120} 秒内有效。`;$('delete-confirmation').hidden=!eligible||!preview.token;}catch(error){$('delete-status').textContent='预览失败：'+error.message;}finally{$('delete-preview').disabled=false;$('delete-scope').disabled=false;}});
$('delete-ack').addEventListener('change',()=>{$('delete-confirm').disabled=!$('delete-ack').checked||!state.deleteToken;});
$('delete-confirm').addEventListener('click',async()=>{if(!state.deleteToken||!$('delete-ack').checked)return;const token=state.deleteToken;state.deleteToken=null;$('delete-confirm').disabled=true;$('delete-preview').disabled=true;$('delete-scope').disabled=true;$('delete-status').textContent='正在删除，请等待逐条结果…';try{const outcome=await jsonPost('/api/deletions/confirm',{token});clear($('delete-preview-content'));for(const r of outcome.results||[]){$('delete-preview-content').append(el('p',r.status==='deleted'?'':'pull-error',`#${r.id}：${r.status==='deleted'?'已删除':r.error||'处理失败'}${r.trash_path?' · '+r.trash_path:''}`));if(r.status==='deleted'){state.checked.delete(r.id);if(state.selected?.id===r.id)$('detail-dialog').close();}}$('delete-confirmation').hidden=true;$('delete-status').textContent='操作已返回，请核对每条记录的实际结果。';await load();}catch(error){$('delete-status').textContent='删除请求失败或状态未知：'+error.message+'。请刷新核对后重新预览。';}finally{$('delete-preview').disabled=false;$('delete-scope').disabled=false;}});
function addHostModel(){const row=el('fieldset','model-config-row');row.append(el('legend',null,'模型配置'));for(const [key,label,required] of [['id','模型标识',true],['checkpoint','检查点绝对路径',true],['model_config','模型配置绝对路径（可选）'],['preset','Preset（可选）'],['policy_python','Policy Python 绝对路径（可选）']]){const labelNode=el('label',null,label),input=el('input');input.dataset.field=key;input.required=!!required;if(['checkpoint','model_config','policy_python'].includes(key))input.pattern='/.*';labelNode.append(input);row.append(labelNode);}const remove=el('button','text-button','移除此模型');remove.type='button';remove.addEventListener('click',()=>row.remove());row.append(remove);$('host-models').append(row);}
$('host-open').addEventListener('click',()=>{$('host-status').textContent='';$('host-dialog').showModal();});$('host-model-add').addEventListener('click',addHostModel);addHostModel();
$('host-enable-eval').addEventListener('change',()=>{const enabled=$('host-enable-eval').checked;$('host-eval-fields').hidden=!enabled;$('host-eval-fields').disabled=!enabled;$('host-benchmark').required=enabled;$('host-eval-config').required=enabled;});
$('host-form').addEventListener('submit',async event=>{event.preventDefault();const payload={id:$('host-id').value.trim(),root:$('host-root').value.trim()};for(const [key,id] of [['ssh','host-ssh'],['renderer_host','host-renderer'],['inference_host','host-inference']])if($(id).value.trim())payload[key]=$(id).value.trim();if($('host-enable-eval').checked){const models={};for(const row of $('host-models').children){const model={};for(const input of row.querySelectorAll('input'))if(input.value.trim())model[input.dataset.field]=input.value.trim();if(models[model.id]){$('host-status').textContent='模型标识重复，请修改。';return;}const id=model.id;delete model.id;models[id]=model;}if(!Object.keys(models).length){$('host-status').textContent='请至少配置一个模型。';return;}payload.benchmark=$('host-benchmark').value.trim();payload.evaluation={config:$('host-eval-config').value.trim(),models};if($('host-icd').value.trim())payload.evaluation.vulkan_icd=$('host-icd').value.trim();}$('host-submit').disabled=true;$('host-status').textContent='正在保存…';try{await jsonPost('/api/hosts',payload);await load();$('host-dialog').close();notice('主机配置已保存。');}catch(error){$('host-status').textContent='保存失败：'+error.message;}finally{$('host-submit').disabled=false;}});
const evaluationState={initialization:'official',fillMissing:false,officialEpisodes:'20',randomEpisodes:'1',randomMaxSeconds:'180',tasks:[],gpus:[],selectedGpus:new Set(),gpuHost:null,gpuModel:null,gpuLoading:false,gpuRequest:0,parallelSupported:false,parallelReason:null,recommendedParallelism:null};
function mainTasks(){return (state.catalog?.tasks||[]).filter(t=>String(t.suite).toLowerCase()==='main').map(t=>({id:String(t.task_id||t.id),label:`${t.task_id||t.id}${t.name?' · '+t.name:''}`}));}
function setupEvaluation(){
fillSelect('evaluation-host',state.evalHosts.map(h=>[h.id,h.label||h.id]),'选择已配置评测的主机');
const valid=new Set(mainTasks().map(t=>t.id));evaluationState.tasks=evaluationState.tasks.filter(id=>valid.has(id));renderEvaluationTasks();setupEvaluationModels();
if(evaluationState.gpuHost!==$('evaluation-host').value||evaluationState.gpuModel!==$('evaluation-model').value)loadEvaluationGpus();
}
function fillMissingOfficialSlots(){return $('evaluation-initialization').value==='official'&&$('evaluation-fill-slots').checked;}
function effectiveEvaluationEpisodes(){return fillMissingOfficialSlots()?20:Number($('evaluation-episodes').value);}
function updateEvaluationControls(){
const busy=!!state.evaluationActive||!!evaluationState.registering;
for(const id of ['evaluation-host','evaluation-model','evaluation-initialization','evaluation-episodes','evaluation-max-seconds','evaluation-note','evaluation-model-version','evaluation-task-search','evaluation-task-add-visible','evaluation-task-clear'])$(id).disabled=busy;
$('evaluation-fill-slots-option').hidden=$('evaluation-initialization').value!=='official';
$('evaluation-fill-slots').disabled=busy||$('evaluation-initialization').value!=='official';
$('evaluation-episodes').disabled=busy||fillMissingOfficialSlots();
for(const input of document.querySelectorAll('#evaluation-task-options input,#evaluation-task-queue button,#evaluation-gpu-options input'))input.disabled=busy||input.dataset.edge==='true';
$('evaluation-model-add').disabled=busy||!!evaluationState.registering||!$('evaluation-host').value||!$('evaluation-model').value;
$('evaluation-model-register').disabled=busy||!!evaluationState.registering;
updateEvaluationParallelism();
$('evaluation-gpu-refresh').disabled=busy||evaluationState.gpuLoading||!$('evaluation-host').value;
$('evaluation-submit').disabled=busy||!$('evaluation-host').value||!$('evaluation-model').value||!evaluationState.tasks.length||evaluationState.gpuLoading||evaluationState.gpuHost!==$('evaluation-host').value||evaluationState.gpuModel!==$('evaluation-model').value||!evaluationState.selectedGpus.size;
}
function updateEvaluationInitialization(){
const mode=$('evaluation-initialization').value;
if(evaluationState.initialization==='random'){evaluationState.randomEpisodes=$('evaluation-episodes').value;evaluationState.randomMaxSeconds=$('evaluation-max-seconds').value;}else if(!evaluationState.fillMissing)evaluationState.officialEpisodes=$('evaluation-episodes').value;
evaluationState.initialization=mode;
evaluationState.fillMissing=fillMissingOfficialSlots();
$('evaluation-episodes').value=evaluationState.fillMissing?'20':mode==='official'?evaluationState.officialEpisodes:evaluationState.randomEpisodes;
$('evaluation-max-seconds').value=mode==='official'?'180':evaluationState.randomMaxSeconds;
$('evaluation-max-seconds').readOnly=mode==='official';
$('evaluation-initialization-help').textContent=mode==='official'?'每任务默认运行 20 个冻结初始状态（slot 00–19），每次仿真固定 180 秒。少于 20 个 Episode 时从 slot 00 开始，仅用于诊断；此模式本身不代表通过正式评测认证。':'自由测试使用每次重新随机生成的初始状态，可调整 Episode 数与仿真时限。结果按实际初始化条件记录。';
}
$('evaluation-initialization').addEventListener('change',()=>{updateEvaluationInitialization();loadEvaluationGpus();});
$('evaluation-fill-slots').addEventListener('change',()=>{if(!evaluationState.fillMissing)evaluationState.officialEpisodes=$('evaluation-episodes').value;evaluationState.fillMissing=fillMissingOfficialSlots();$('evaluation-episodes').value=evaluationState.fillMissing?'20':evaluationState.officialEpisodes;updateEvaluationControls();});
$('evaluation-episodes').addEventListener('input',updateEvaluationControls);
$('evaluation-parallelism').addEventListener('change',updateEvaluationControls);
$('evaluation-parallel-apply').addEventListener('click',()=>{if(evaluationState.recommendedParallelism){$('evaluation-parallelism').value=String(evaluationState.recommendedParallelism);updateEvaluationControls();}});
function setupEvaluationModels(){const host=state.evalHosts.find(h=>h.id===$('evaluation-host').value);fillSelect('evaluation-model',(host?.models||[]).map(m=>[m.id,m.label||m.id]),'选择已配置模型');updateEvaluationControls();}
function closeModelRegistration(){ $('evaluation-model-registration').hidden=true;$('evaluation-model-add').setAttribute('aria-expanded','false');}
$('evaluation-model-add').addEventListener('click',()=>{const box=$('evaluation-model-registration');if(!box.hidden){closeModelRegistration();return;}evaluationState.registrationHost=$('evaluation-host').value;evaluationState.registrationBase=$('evaluation-model').value;$('evaluation-model-base').value=evaluationState.registrationBase+' · '+evaluationState.registrationHost;$('evaluation-model-status').textContent='';box.hidden=false;$('evaluation-model-add').setAttribute('aria-expanded','true');$('evaluation-model-id').focus();});
$('evaluation-model-cancel').addEventListener('click',closeModelRegistration);
$('evaluation-model-register').addEventListener('click',async()=>{
const host=evaluationState.registrationHost,base_model=evaluationState.registrationBase,id=$('evaluation-model-id').value.trim(),checkpoint=$('evaluation-model-checkpoint').value.trim(),status=$('evaluation-model-status');
if(!id||!checkpoint.startsWith('/')||/[\r\n]/.test(id+checkpoint)){status.textContent='请填写稳定模型标识和执行主机上的检查点绝对路径（单行）。';return;}
if(host!==$('evaluation-host').value){status.textContent='执行主机已改变，请重新打开添加模型版本。';return;}
const previousGpus=new Set(evaluationState.selectedGpus),previousParallelism=$('evaluation-parallelism').value;
evaluationState.registering=true;updateEvaluationControls();status.textContent='正在保存…';
try{await jsonPost('/api/host-models',{host,id,checkpoint,base_model});const data=await request('/api/data');state.evalHosts=Array.isArray(data.eval_hosts)?data.eval_hosts:state.evalHosts;if($('evaluation-host').value===host){setupEvaluationModels();$('evaluation-model').value=id;closeModelRegistration();const loaded=await loadEvaluationGpus();if(loaded){const available=new Set(evaluationState.gpus.map(g=>Number(g.id)));evaluationState.selectedGpus=new Set([...previousGpus].filter(g=>available.has(g)));$('evaluation-gpu-options').querySelectorAll('input').forEach((input,index)=>{input.checked=evaluationState.selectedGpus.has(Number(evaluationState.gpus[index].id));});$('evaluation-parallelism').value=previousParallelism;}}$('evaluation-status').textContent='模型配置已保存，尚未启动评测。';$('evaluation-model-id').value='';$('evaluation-model-checkpoint').value='';}catch(error){status.textContent='保存失败：'+error.message;}finally{evaluationState.registering=false;updateEvaluationControls();}
});
function filteredEvaluationTasks(){const query=$('evaluation-task-search').value.trim().toLowerCase();return mainTasks().filter(t=>t.label.toLowerCase().includes(query));}
function renderEvaluationQueue(){
const tasks=mainTasks(),box=$('evaluation-task-queue');clear(box);
evaluationState.tasks.forEach((id,index)=>{const task=tasks.find(t=>t.id===id),row=el('li','queue-item'),label=el('span','queue-name',task?.label||id),controls=el('div','queue-controls');row.append(label);
for(const [text,title,delta] of [['↑','上移',-1],['↓','下移',1],['×','移除',0]]){const button=el('button','queue-button',text);button.type='button';button.setAttribute('aria-label',`${title} ${task?.label||id}`);button.dataset.edge=String((delta<0&&index===0)||(delta>0&&index===evaluationState.tasks.length-1));button.disabled=!!state.evaluationActive||button.dataset.edge==='true';button.addEventListener('click',()=>{if(delta){const next=index+delta;[evaluationState.tasks[index],evaluationState.tasks[next]]=[evaluationState.tasks[next],evaluationState.tasks[index]];}else evaluationState.tasks.splice(index,1);renderEvaluationTasks();const targetIndex=delta?index+delta:Math.min(index,evaluationState.tasks.length-1);$('evaluation-task-queue').children[targetIndex]?.querySelector('button:not(:disabled)')?.focus();});controls.append(button);}row.append(controls);box.append(row);});
$('evaluation-task-empty').hidden=!!evaluationState.tasks.length;$('evaluation-task-count').textContent=`已选 ${evaluationState.tasks.length} / ${tasks.length} 个任务`;
updateEvaluationControls();
}
function renderEvaluationTasks(){
const box=$('evaluation-task-options');clear(box);const tasks=filteredEvaluationTasks();
if(!tasks.length)box.append(el('p','method-note',mainTasks().length?'没有匹配的任务。已选任务仍保留在队列中。':'暂无可用 Main 任务。'));
for(const task of tasks){const label=el('label','check-label task-choice'),checkbox=el('input');checkbox.type='checkbox';checkbox.checked=evaluationState.tasks.includes(task.id);checkbox.addEventListener('change',()=>{if(checkbox.checked)evaluationState.tasks.push(task.id);else evaluationState.tasks=evaluationState.tasks.filter(id=>id!==task.id);renderEvaluationQueue();});label.append(checkbox,el('span',null,task.label));box.append(label);}renderEvaluationQueue();
}
function updateEvaluationParallelism(){
const select=$('evaluation-parallelism'),help=$('evaluation-parallel-help'),apply=$('evaluation-parallel-apply'),official=$('evaluation-initialization').value==='official';
const ready=!evaluationState.gpuLoading&&evaluationState.gpuHost===$('evaluation-host').value&&evaluationState.gpuModel===$('evaluation-model').value;
const supported=official&&ready&&evaluationState.parallelSupported,limit=supported?Math.max(1,Math.min(4,effectiveEvaluationEpisodes()||1)):1;
for(const option of select.options)option.disabled=Number(option.value)>limit;
// Preserve a choice during refresh; validate once the new inventory arrives.
if((!evaluationState.gpuLoading||!official)&&Number(select.value)>limit)select.value='1';
select.disabled=!!state.evaluationActive||!supported;
apply.hidden=true;apply.disabled=!!state.evaluationActive;evaluationState.recommendedParallelism=null;
if(!official){help.textContent='自由测试仅支持每张 GPU 1 路仿真。';return;}
if(evaluationState.gpuLoading){help.textContent='正在读取实时显存与并行支持情况…';return;}
if(!supported){help.textContent=evaluationState.parallelReason||'当前主机或模型未提供并行支持，使用每张 GPU 1 路。';return;}
const selected=evaluationState.gpus.filter(g=>evaluationState.selectedGpus.has(Number(g.id)));
if(!selected.length){help.textContent='选择 GPU 后显示显存建议；默认每张 GPU 1 路。';return;}
if(selected.some(g=>g.recommended_parallelism===0)){evaluationState.recommendedParallelism=0;help.textContent='所选 GPU 中有设备的空闲显存低于单路估算，建议释放显存或换卡。';return;}
if(selected.some(g=>!Number.isInteger(g.recommended_parallelism)||g.recommended_parallelism<1)){help.textContent='所选 GPU 的显存建议暂不可用；可手动选择 1–'+limit+' 路。';return;}
const recommendation=Math.min(limit,...selected.map(g=>g.recommended_parallelism));evaluationState.recommendedParallelism=recommendation;
help.textContent=`按所选 GPU 的最小可用显存建议：每张 GPU ${recommendation} 路（最多 4 路，且不超过 Episode 数）。显存会变化，建议不保证运行成功。`;
apply.hidden=Number(select.value)===recommendation;
}
async function loadEvaluationGpus(){
const host=$('evaluation-host').value,model=$('evaluation-model').value,token=++evaluationState.gpuRequest,sameContext=evaluationState.gpuHost===host&&evaluationState.gpuModel===model,previous=sameContext?new Set(evaluationState.selectedGpus):null;
if(!sameContext)$('evaluation-parallelism').value='1';
evaluationState.gpuHost=host;evaluationState.gpuModel=model;evaluationState.gpus=[];evaluationState.parallelSupported=false;evaluationState.parallelReason=null;if(!sameContext)evaluationState.selectedGpus.clear();evaluationState.gpuLoading=!!host;clear($('evaluation-gpu-options'));$('evaluation-gpu-status').textContent=host?'正在读取主机 GPU…':'请先选择执行主机';updateEvaluationControls();if(!host)return;
try{const query=new URLSearchParams({host});if(model)query.set('model',model);const data=await request('/api/evaluations/gpus?'+query);if(token!==evaluationState.gpuRequest||$('evaluation-host').value!==host||$('evaluation-model').value!==model)return;
if(data.host!==host||(data.model!==undefined&&data.model!==model))throw new Error('GPU 清单与所选主机 / 模型不一致，请刷新');
evaluationState.parallelSupported=data.parallel_supported===true;evaluationState.parallelReason=data.parallel_reason||null;
evaluationState.gpus=Array.isArray(data.gpus)?data.gpus:[];
const available=new Set(evaluationState.gpus.map(g=>Number(g.id)));evaluationState.selectedGpus.clear();if(previous){for(const id of previous)if(available.has(id))evaluationState.selectedGpus.add(id);}
if(!previous&&data.default_gpu!==null&&data.default_gpu!==undefined&&available.has(Number(data.default_gpu)))evaluationState.selectedGpus.add(Number(data.default_gpu));
$('evaluation-gpu-status').textContent=evaluationState.gpus.length?`检测到 ${evaluationState.gpus.length} 张 GPU；请选择执行设备`:'该主机没有可用 GPU，无法启动';
for(const gpu of evaluationState.gpus){const label=el('label','check-label gpu-choice'),checkbox=el('input');checkbox.type='checkbox';checkbox.checked=evaluationState.selectedGpus.has(Number(gpu.id));checkbox.addEventListener('change',()=>{if(checkbox.checked)evaluationState.selectedGpus.add(Number(gpu.id));else evaluationState.selectedGpus.delete(Number(gpu.id));updateEvaluationControls();});const text=el('span');text.append(el('strong',null,`GPU ${gpu.id} · ${gpu.name||'未知型号'}`),el('small',null,`${typeof gpu.memory_mib==='number'?number(gpu.memory_mib/1024,1)+' GiB VRAM':'显存未知'}${gpu.bus?' · '+gpu.bus:''}`));if(typeof gpu.memory_used_mib==='number'||typeof gpu.memory_free_mib==='number')text.append(el('small',null,`已用 ${typeof gpu.memory_used_mib==='number'?number(gpu.memory_used_mib/1024,1)+' GiB':'未知'} · 空闲 ${typeof gpu.memory_free_mib==='number'?number(gpu.memory_free_mib/1024,1)+' GiB':'未知'}`));label.append(checkbox,text);$('evaluation-gpu-options').append(label);}
return true;
}catch(error){if(token!==evaluationState.gpuRequest)return;evaluationState.selectedGpus.clear();$('evaluation-gpu-status').textContent='GPU 读取失败：'+error.message;}finally{if(token===evaluationState.gpuRequest){evaluationState.gpuLoading=false;updateEvaluationControls();}}
}
$('evaluation-task-search').addEventListener('input',renderEvaluationTasks);
$('evaluation-task-add-visible').addEventListener('click',()=>{for(const t of filteredEvaluationTasks())if(!evaluationState.tasks.includes(t.id))evaluationState.tasks.push(t.id);renderEvaluationTasks();});
$('evaluation-task-clear').addEventListener('click',()=>{evaluationState.tasks=[];renderEvaluationTasks();});
$('evaluation-gpu-refresh').addEventListener('click',loadEvaluationGpus);
$('evaluation-host').addEventListener('change',()=>{ closeModelRegistration(); $('evaluation-model').value='';setupEvaluationModels();loadEvaluationGpus();});
$('evaluation-model').addEventListener('change',()=>{closeModelRegistration();loadEvaluationGpus();});
$('evaluation-open').addEventListener('click',()=>{setupEvaluation();if(!state.evalHosts.length)$('evaluation-status').textContent='暂无已配置评测的主机，请先添加主机与模型。';$('evaluation-dialog').showModal();if($('evaluation-host').value&&!state.evaluationActive)loadEvaluationGpus();});
const evaluationLabels={queued:'排队中',starting:'启动中',running:'运行中',stopping:'正在停止',stopped:'已停止',cancelled:'已取消',skipped:'已跳过',unknown:'状态未知',completed:'执行完成',partial:'部分完成',error:'执行失败',idle:'空闲'};
const evaluationTerminal=new Set(['completed','partial','error','stopped','cancelled','skipped']);
const monitorState={jobs:[],timer:null,loading:false,confirm:null,stopping:new Set(),errors:new Map(),signatures:new Map(),statuses:new Map(),resultRevisions:new Map(),focus:null};
function evaluationTasks(job){return Array.isArray(job.task_results)?job.task_results:Array.isArray(job.tasks)?job.tasks.map(task=>typeof task==='string'?{task,status:'queued'}:task):[];}
function focusEvaluation(id){monitorState.focus=id;location.hash='evaluation-jobs';$('evaluation-jobs').focus({preventScroll:true});$('evaluation-jobs').scrollIntoView({behavior:'smooth',block:'start'});const card=document.getElementById('evaluation-job-'+id);if(card){card.open=true;card.focus({preventScroll:true});}}
function appendEvaluationMetrics(box,source){
if(Array.isArray(source)){
for(const row of source){
const section=el('div','evaluation-live-progress'),values=row.values||row,task=row.task??values.task,title=[];
if(present(task))title.push(mainTasks().find(t=>t.id===String(task))?.label||display(task));
if(present(row.gpu))title.push('GPU '+display(row.gpu));
if(title.length)section.append(el('strong',null,title.join(' · ')));
if(row.failed_attempts) section.append(el('p','method-note',`运行异常 ${row.failed_attempts} 次（含重试，不计入已完成数）`));
const activeRuns=row.active_runs??values.active_runs;
const parallel=row.parallelism>1||activeRuns?.length>1;
const totals={episodes_completed:values.episodes_completed??row.completed_runs,episodes_total:values.episodes_total??row.total_runs};
appendEvaluationMetrics(section,parallel?{...totals,status:row.status,active_runs:activeRuns}:{...values,...totals,status:values.status??row.status});
if(!section.querySelector('p'))section.append(el('p','evaluation-live-metrics','等待当前 Episode 的进度上报'));
if(section.children.length)box.append(section);
}
return;
}
if(!source||typeof source!=='object')return;
const values=[],completed=source.episodes_completed,total=source.episodes_total,current=source.current_episode??source.episode,steps=source.completed_control_steps??source.control_steps;
if(present(completed))values.push(`Episode 已完成 ${display(completed)}${present(total)?' / '+display(total):''}`);
if(present(current))values.push(`当前 Episode ${display(current)}`);
if(present(source.frozen_slot))values.push(`slot ${String(source.frozen_slot).padStart(2,'0')}`);
if(present(steps))values.push(`控制步 ${display(steps)}${present(source.max_control_steps)?' / '+display(source.max_control_steps):''}`);
for(const [key,label] of [['sim_seconds','仿真秒'],['policy_calls','策略调用'],['ps','PS'],['wall_seconds','耗时秒']])if(present(source[key]))values.push(`${label} ${key.endsWith('_seconds')&&typeof source[key]==='number'?number(source[key],1):display(source[key])}`);
if(present(source.status))values.push(evaluationLabels[source.status]||({episode_start:'Episode 启动中',episode_running:'Episode 运行中',episode_complete:'Episode 完成',episode_completed:'Episode 完成',initializing:'初始化中',loading:'加载中'})[source.status]||'执行中');
if(present(source.success))values.push(`成功判定 ${source.success===true?'成功':source.success===false?'失败':display(source.success)}`);
if(values.length)box.append(el('p','evaluation-live-metrics',values.join(' · ')));
if(source.active_runs?.length){
const slots=el('div','evaluation-active-runs');
for(const active of source.active_runs){
const slot=el('div','evaluation-live-progress'),match=String(active.run).match(/-slot-(\d{2})$/),frozen=active.values?.frozen_slot??match?.[1];
slot.append(el('strong',null,present(frozen)?'槽位 '+String(frozen).padStart(2,'0'):display(active.run)));
const {frozen_slot,current_episode,...metrics}=active.values||{};
appendEvaluationMetrics(slot,metrics);
if(!slot.querySelector('p'))slot.append(el('p','evaluation-live-metrics','等待进度上报'));
slots.append(slot);
}
box.append(slots);
}
}
function evaluationInitializationLabel(job){
const mode=job.initialization;
if(mode==='official')return '官方冻结初始状态';
if(mode==='random')return '自由测试 · 重新随机初始化';
return present(mode)?'初始化：'+display(mode):'旧版批次 · 初始化模式未知';
}
const checkingJobs=new Set();
function jobHealth(job){
  const live=job.liveness,terminal=evaluationTerminal.has(job.status);
  const exited=job.failure_kind==='unexpected_exit'||(job.status==='error'&&job.error?.startsWith('Detached runner exited before final state'));
  const stale=!terminal&&(!live?.checked_at||!(Date.now()-Date.parse(live.checked_at)<30000));
  if(exited)return {label:'异常中断',tone:'error',ended:true};
  if(terminal)return {label:evaluationLabels[job.status],tone:job.status};
  if(job.status==='unknown'||live?.state==='unknown'||monitorState.offline)return {label:'存活未知',tone:'unknown',uncertain:true};
  if(stale||live.state!=='alive'||live.process_alive!==true)return {label:live?'核验已过期':'等待核验',tone:'unknown',uncertain:true};
  return {label:(evaluationLabels[job.status]||job.status)+' · 进程存活',tone:job.status};
}
async function checkJob(id){
  if(checkingJobs.has(id))return;
  checkingJobs.add(id);monitorState.errors.delete(id);renderEvaluationJobs();
  try{
    await jsonPost('/api/evaluations/'+encodeURIComponent(id)+'/check',{});
    await refreshEvaluationJobs();
  }catch(e){monitorState.errors.set(id,'核验失败：'+e.message);}
  finally{checkingJobs.delete(id);renderEvaluationJobs();}
}
function appendHealth(box,job,health){
  const live=job.liveness,active=!evaluationTerminal.has(job.status);
  if(!active&&!health.ended)return;
  const strip=el('div','job-health health-'+health.tone);
  const content=el('div'),flag=v=>v===true?'存活':v===false?'未发现':'未知';
  content.append(el('strong',null,health.ended?'评测意外退出，未完成的记录不计入成功率':health.label));
  if(live){
    const count=Number.isInteger(live.process_count)?'（'+live.process_count+' 个）':'';
    content.append(el('small',null,'tmux 会话 '+flag(live.tmux_alive)+' · 评测进程 '+flag(live.process_alive)+count+' · '+(active&&health.uncertain?'上次检测 ':'检测时间 ')+date(live.checked_at)));
    if(live.reason&&health.uncertain)content.append(el('small',null,live.reason));
  }
  strip.append(content);
  if(active&&job.tmux_session){
    const btn=el('button','button small',checkingJobs.has(job.id)?'核验中…':'立即核验');
    btn.type='button';btn.disabled=checkingJobs.has(job.id);btn.dataset.action='probe';
    btn.addEventListener('click',()=>checkJob(job.id));strip.append(btn);
  }
  box.append(strip);
}
function evaluationCard(job){
const health=jobHealth(job);
if(health.ended||health.uncertain){
  const normalize=row=>evaluationTerminal.has(row.status)||row.status==='idle'?row:{...row,status:health.ended?(row.status==='queued'?'skipped':'error'):'unknown'};
  job={...job,task_results:evaluationTasks(job).map(normalize),workers:(job.workers||job.devices||[]).map(normalize)};
}

const card=el('details','evaluation-batch');card.id='evaluation-job-'+job.id;card.tabIndex=-1;card.open=!evaluationTerminal.has(job.status)||monitorState.focus===job.id;
const summary=el('summary','evaluation-batch-heading'),title=el('div');title.append(el('strong',null,`${display(job.host)} / ${display(job.model)}`),el('small',null,`${display(job.tmux_session||job.id)} · ${date(job.created_at||job.started_at)} · ${evaluationInitializationLabel(job)}`));appendVersion(title,[job]);summary.append(title,el('span','evaluation-state state-'+health.tone,health.label));card.append(summary);
const box=el('div','evaluation-batch-body');card.append(box);appendHealth(box,job,health);box.append(el('p','evaluation-session',job.tmux_session?`批次 ${display(job.id)} · tmux ${display(job.tmux_session)}`:`批次 ${display(job.id)} · 旧版任务（未记录 tmux 会话）`));
if(job.fill_missing_slots)box.append(el('p','method-note',`补齐官方槽位：每任务目标 slot 00–19，共 20 个；${evaluationTasks(job).length} 个任务合计 ${evaluationTasks(job).length*20} 个目标槽位。仅执行缺失槽位，已有有效结果保留。`));
if(job.initialization==='official'&&Number.isInteger(job.episodes)&&job.episodes>=1&&job.episodes<=20)box.append(el('p','method-note',`冻结初始状态 slot 00–${String(job.episodes-1).padStart(2,'0')}${job.episodes<20?' · 子集诊断':''} · 初始化模式本身不代表正式评测认证`));
box.append(el('p',null,`每张 GPU ${Number.isInteger(job.parallelism)?job.parallelism:1} 路并行 · 每任务 ${display(job.episodes)} Episode · 每次最多 ${display(job.max_seconds)} 仿真秒`));if(job.model_version)box.append(el('p','model-version','模型版本备注：'+job.model_version));if(job.note)box.append(el('p',null,'备注：'+job.note));if(job.error&&!health.ended)box.append(el('p','pull-error',job.error));if(present(job.imported)||present(job.runs))box.append(el('p',null,'已导入记录：'+display(job.imported??job.runs)));if(job.connection_error)box.append(el('p','pull-error','未能核验执行状态：'+job.connection_error));if(job.last_seen_at&&!job.liveness)box.append(el('p','evaluation-session','最近核验：'+date(job.last_seen_at)));
const tasks=evaluationTasks(job),done=tasks.filter(t=>evaluationTerminal.has(t.status)).length,progress=el('progress','evaluation-progress-bar');progress.max=Math.max(1,tasks.length);progress.value=done;progress.setAttribute('aria-label',`已结束 ${done} / ${tasks.length} 项任务`);box.append(progress,el('p','evaluation-summary',`${tasks.length} 项任务 · 已结束 ${done} · 运行 ${tasks.filter(t=>t.status==='running').length} · 排队 ${tasks.filter(t=>t.status==='queued').length}`));
if(job.status==='unknown')box.append(el('p','pull-error','暂时无法核验执行主机状态；不视为完成。恢复连接后会继续检查。'));
if(health.ended||health.uncertain){
  for(const row of Array.isArray(job.progress)?job.progress:[]){
    if(Number.isInteger(row.completed_runs))box.append(el('p','method-note',row.task+' · 上次记录已完成 '+row.completed_runs+' / '+row.total_runs+' 个 Episode'));
  }
}else{
  box.append(el('p','method-note','结果在每项任务完成后入库。'));appendEvaluationMetrics(box,job.progress);appendEvaluationMetrics(box,job.current_episode);
}
const devices=job.workers||job.devices||[];if(Array.isArray(devices)&&devices.length){const section=el('div','evaluation-devices');for(const device of devices){const gpu=device.gpu??device.id??device.gpu_id,current=device.current_task??device.task;const item=el('article','operation-record');item.append(el('strong',null,`GPU ${display(gpu)} · ${evaluationLabels[device.status]||display(device.status)}`),el('p',null,present(current)?(health.ended||health.uncertain?'上次任务：':'当前任务：')+display(current):'当前无任务'));if(!health.ended&&!health.uncertain)appendEvaluationMetrics(item,device.progress);section.append(item);}box.append(section);}
const list=el('ol','evaluation-job-tasks');for(const task of tasks){const row=el('li','operation-record'),gpu=task.gpu??task.gpu_id;row.append(el('strong',null,`${display(task.task??task.task_id??task.id)} · ${evaluationLabels[task.status]||display(task.status)}`),el('p',null,present(gpu)?`GPU ${display(gpu)}`:(health.ended?'未分配 GPU':'等待分配 GPU')));if(task.no_op)row.append(el('p','method-note','全部目标槽位已有有效结果，本任务无需执行。'));for(const [key,label] of [['scheduled_slots','本批执行槽位'],['covered_slots','已有有效槽位']])if(Array.isArray(task[key]))row.append(el('p','evaluation-session',label+'：'+(task[key].length?task[key].map(slot=>String(slot).padStart(2,'0')).join('、'):'无')));if(present(task.imported)||present(task.runs))row.append(el('p',null,'已导入：'+display(task.imported??task.runs)));if(!health.ended&&!health.uncertain){appendEvaluationMetrics(row,task.progress);appendEvaluationMetrics(row,task.current_episode);}if(task.error&&task.failure_kind!=='unexpected_exit')row.append(el('p','pull-error',task.error));if(task.output_dir||task.output||task.workspace)row.append(el('p','evaluation-session','输出：'+display(task.output_dir||task.output||task.workspace)));list.append(row);}box.append(list);
const logs=Array.isArray(job.logs)?job.logs.join('\n'):job.logs||job.log_tail;const logDetails=el('details','evaluation-logs');logDetails.append(el('summary',null,'运行日志'),el('pre','operation-log',logs||'暂无日志；等待执行主机更新。'));box.append(logDetails);
if(!evaluationTerminal.has(job.status)&&!job.tmux_session)box.append(el('p','method-note','旧版任务未提供 tmux 会话，无法在此安全停止；请由执行主机管理员核验原进程。此卡片仅展示已有状态。'));
if(!evaluationTerminal.has(job.status)&&job.tmux_session){const controls=el('div','evaluation-stop');if(monitorState.confirm===job.id){controls.append(el('p',null,'确认停止这个批次？正在运行的任务将终止，未启动的任务不再派发。已导入记录保留。'));const cancel=el('button','button small','取消'),confirm=el('button','button danger small','确认停止此批次');cancel.type=confirm.type='button';cancel.dataset.action='cancel';confirm.dataset.action='confirm';cancel.addEventListener('click',()=>{monitorState.confirm=null;renderEvaluationJobs();});confirm.disabled=monitorState.stopping.has(job.id);confirm.addEventListener('click',()=>stopEvaluation(job.id));controls.append(cancel,confirm);}else{const stop=el('button','button danger small',job.status==='stopping'?'正在停止…':'停止批次…');stop.type='button';stop.disabled=job.status==='stopping'||monitorState.stopping.has(job.id);stop.addEventListener('click',()=>{monitorState.confirm=job.id;renderEvaluationJobs();});controls.append(stop);}if(monitorState.errors.has(job.id))controls.append(el('p','pull-error',monitorState.errors.get(job.id)));box.append(controls);}
return card;
}
function renderEvaluationJobs(){
const groups=[['evaluation-active-jobs',false],['evaluation-history-jobs',true]];for(const [id,terminal]of groups){const root=$(id),jobs=monitorState.jobs.filter(j=>evaluationTerminal.has(j.status)===terminal),valid=new Set(jobs.map(j=>'evaluation-job-'+j.id));for(const child of [...root.children])if(!valid.has(child.id))child.remove();if(!jobs.length){if(!root.children.length)root.append(el('p','method-note evaluation-empty',terminal?'暂无历史批次。':'没有正在执行的批次。'));continue;}root.querySelector('.evaluation-empty')?.remove();for(const job of jobs){const signature=JSON.stringify([job,jobHealth(job).label,checkingJobs.has(job.id),monitorState.confirm===job.id,monitorState.stopping.has(job.id),monitorState.errors.get(job.id)]),previous=document.getElementById('evaluation-job-'+job.id);if(previous&&monitorState.signatures.get(job.id)===signature)continue;const next=evaluationCard(job);if(previous){next.open=previous.open;const oldLog=previous.querySelector('.evaluation-logs');if(oldLog)next.querySelector('.evaluation-logs').open=oldLog.open;const activeAction=previous.contains(document.activeElement)?document.activeElement.dataset.action:null,logPosition=previous.querySelector('.operation-log')?.scrollTop;previous.replaceWith(next);if(logPosition)next.querySelector('.operation-log').scrollTop=logPosition;if(activeAction)next.querySelector('[data-action="'+activeAction+'"]')?.focus({preventScroll:true});if(next.parentNode!==root)root.append(next);}else root.append(next);monitorState.signatures.set(job.id,signature);}}
$('evaluation-job-count').textContent=`${monitorState.jobs.filter(j=>!evaluationTerminal.has(j.status)).length} 个未结束批次`;
}
async function stopEvaluation(id){if(monitorState.confirm!==id||monitorState.stopping.has(id))return;monitorState.stopping.add(id);monitorState.errors.delete(id);renderEvaluationJobs();try{const job=await jsonPost('/api/evaluations/'+encodeURIComponent(id)+'/stop',{});if(job?.id){monitorState.jobs=monitorState.jobs.map(j=>j.id===id?job:j);}monitorState.confirm=null;await refreshEvaluationJobs();}catch(error){monitorState.errors.set(id,'停止请求失败：'+error.message);}finally{monitorState.stopping.delete(id);renderEvaluationJobs();}}
async function refreshEvaluationJobs(){if(monitorState.loading)return;monitorState.loading=true;$('evaluation-jobs-refresh').disabled=true;try{const data=await request('/api/evaluations',{signal:AbortSignal.timeout(10000)}),jobs=Array.isArray(data)?data:Array.isArray(data.jobs)?data.jobs:Array.isArray(data.evaluations)?data.evaluations:[];let changed=false;for(const job of jobs){const before=monitorState.statuses.get(job.id);if(before&&!evaluationTerminal.has(before)&&evaluationTerminal.has(job.status))changed=true;monitorState.statuses.set(job.id,job.status);const revision=job.result_revision;if(Number.isInteger(revision)){if(revision!==(monitorState.resultRevisions.get(job.id)??0))changed=true;monitorState.resultRevisions.set(job.id,revision);}}monitorState.offline=false;monitorState.jobs=jobs;renderEvaluationJobs();$('evaluation-monitor-status').textContent='已更新 '+new Date().toLocaleTimeString('zh-CN',{hour12:false})+' · 每 3 秒自动检查';if(changed)await load();}catch(error){monitorState.offline=true;renderEvaluationJobs();$('evaluation-monitor-status').textContent='状态读取失败：'+error.message+'；保留上次状态并自动重试。';}finally{monitorState.loading=false;$('evaluation-jobs-refresh').disabled=false;}}
async function pollEvaluationJobs(){clearTimeout(monitorState.timer);await refreshEvaluationJobs();monitorState.timer=setTimeout(pollEvaluationJobs,3000);}
$('evaluation-jobs-refresh').addEventListener('click',refreshEvaluationJobs);
$('evaluation-form').addEventListener('submit',async event=>{event.preventDefault();if(state.evaluationActive||$('evaluation-submit').disabled)return;
state.evaluationActive=true;updateEvaluationControls();$('evaluation-status').textContent='正在核验最新 GPU 显存…';
const chosenParallelism=$('evaluation-parallelism').value,chosenGpus=[...evaluationState.selectedGpus].sort().join(','),previousRecommendation=evaluationState.recommendedParallelism;
const refreshed=await loadEvaluationGpus();
if(!refreshed||!evaluationState.selectedGpus.size||[...evaluationState.selectedGpus].sort().join(',')!==chosenGpus||$('evaluation-parallelism').value!==chosenParallelism){state.evaluationActive=false;updateEvaluationControls();$('evaluation-status').textContent='GPU 信息或可用并行路数已变化，请核对后重新启动。';return;}
const currentRecommendation=evaluationState.recommendedParallelism;
if(Number.isInteger(previousRecommendation)&&Number.isInteger(currentRecommendation)&&currentRecommendation<previousRecommendation&&Number(chosenParallelism)>currentRecommendation){state.evaluationActive=false;updateEvaluationControls();$('evaluation-status').textContent='空闲显存减少，显存建议已更新。请核对后启动。';return;}
const payload={host:$('evaluation-host').value,model:$('evaluation-model').value,tasks:[...evaluationState.tasks],gpus:[...evaluationState.selectedGpus],initialization:$('evaluation-initialization').value,parallelism:Number($('evaluation-parallelism').value),episodes:effectiveEvaluationEpisodes(),...(fillMissingOfficialSlots()?{fill_missing_slots:true}:{}),max_seconds:$('evaluation-initialization').value==='official'?180:Number($('evaluation-max-seconds').value),note:$('evaluation-note').value,model_version:$('evaluation-model-version').value.trim()};
$('evaluation-status').textContent='正在提交评测…';try{const job=await jsonPost('/api/evaluation-launches',payload);monitorState.jobs=[job,...monitorState.jobs.filter(j=>j.id!==job.id)];monitorState.statuses.set(job.id,job.status);monitorState.focus=job.id;renderEvaluationJobs();$('evaluation-dialog').close();focusEvaluation(job.id);$('evaluation-status').textContent='已提交，可在评测任务中查看进度';refreshEvaluationJobs();}catch(error){$('evaluation-status').textContent='无法启动评测：'+error.message;}finally{state.evaluationActive=false;updateEvaluationControls();}});

load();
pollEvaluationJobs();

function setResultsCollapsed(collapsed){$('results-content').hidden=collapsed;$('results-toggle').setAttribute('aria-expanded',String(!collapsed));$('results-toggle').textContent=collapsed?'展开记录':'收起记录';try{localStorage.setItem('dojo-results-collapsed',String(collapsed));}catch{}}
$('results-toggle').addEventListener('click',()=>setResultsCollapsed(!$('results-content').hidden));
try{setResultsCollapsed(localStorage.getItem('dojo-results-collapsed')==='true');}catch{}
const setupState={fingerprint:null,endpoint:null,busy:false,active:false,id:null};
function setupMetric(value){return typeof value==='number'&&Number.isFinite(value)&&value>=0;}
function setupBytes(value){if(!setupMetric(value))return '—';const units=['B','KiB','MiB','GiB','TiB'];let i=0;while(value>=1024&&i<units.length-1){value/=1024;i++;}return number(value,i?1:0)+' '+units[i];}
function setupDuration(value){if(!setupMetric(value))return '—';if(value>0&&value<1)return '不足 1 秒';const seconds=Math.floor(value);return seconds>=3600?`${Math.floor(seconds/3600)} 小时 ${Math.floor(seconds%3600/60)} 分`:seconds>=60?`${Math.floor(seconds/60)} 分 ${seconds%60} 秒`:`${seconds} 秒`;}
function renderSetupJob(job){
 const labels={pending:'等待中',running:'进行中',success:'已完成',error:'失败'};
 const current=job.steps?.find(step=>step.status==='running');
 const live=current?[setupMetric(current.percent)?number(current.percent,1)+'%':null,setupMetric(current.speed_bps)?setupBytes(current.speed_bps)+'/s':null,setupMetric(current.eta_seconds)?'本步剩余约 '+setupDuration(current.eta_seconds):null]:[];
 const summary=[labels[job.status]||'状态未知',job.host,job.stage,job.message,...live].filter(Boolean).join(' · ');
 $('setup-latest-summary').textContent='最新主机配置 · '+summary;$('setup-latest-notice').textContent='';$('setup-status').textContent=summary;
 $('setup-logs').textContent=Array.isArray(job.logs)?job.logs.filter(line=>typeof line==='string').join('\n'):'';
 for(const id of ['setup-progress','setup-latest-progress']){
  const target=$(id),left=target.querySelector('.setup-table-scroll')?.scrollLeft||0;clear(target);const steps=Array.isArray(job.steps)?job.steps.filter(step=>step&&typeof step==='object'):[];
  const heading=el('div','setup-progress-heading');heading.append(el('strong',null,'配置步骤'),el('span',null,steps.length?`${steps.filter(step=>step.status==='success').length} / ${steps.length} 步已完成`:'历史任务未记录分步进度'));target.append(heading);if(!steps.length)continue;
  const scroll=el('div','setup-table-scroll'),table=el('table','setup-step-table'),thead=el('thead'),header=el('tr');for(const title of ['步骤','状态','进度','已传输 / 总量','速度','预计剩余','耗时'])header.append(el('th',null,title));thead.append(header);table.append(thead);const body=el('tbody');
  for(const [index,step] of steps.entries()){
   const row=el('tr','setup-step '+(['pending','running','success','error'].includes(step.status)?step.status:'pending'));row.append(el('td','setup-step-label',`${index+1}. ${step.label||'未命名步骤'}`));const statusCell=el('td');statusCell.append(el('span','setup-step-status',labels[step.status]||'未知'));row.append(statusCell);const progress=el('td','setup-step-progress');
   if(setupMetric(step.percent)&&step.percent<=100){const meter=el('progress');meter.max=100;meter.value=step.percent;meter.setAttribute('aria-label',`${step.label||'步骤'}进度`);progress.append(el('span',null,number(step.percent,1)+'%'),meter);}else progress.append(el('span',null,'—'));row.append(progress);
   const transfer=['bytes','total_bytes','speed_bps'].some(key=>setupMetric(step[key]));row.append(el('td',null,transfer?setupBytes(step.bytes)+' / '+setupBytes(step.total_bytes):'—'),el('td',null,transfer&&setupMetric(step.speed_bps)?setupBytes(step.speed_bps)+'/s':'—'),el('td',null,transfer?setupDuration(step.eta_seconds):'—'),el('td',null,setupDuration(step.elapsed_seconds)));body.append(row);
  }
  table.append(body);scroll.append(table);target.append(scroll);scroll.scrollLeft=left;
 }
}
async function loadLatestSetup(){
 if(setupState.active||setupState.busy)return;
 try{const latest=await request('/api/setup/latest');if(setupState.active||setupState.busy)return;if(!latest.id){$('setup-latest-summary').textContent='主机配置 · 暂无配置任务';return;}setupState.id=latest.id;renderSetupJob(latest);if(latest.status==='running'){setupState.active=true;updateSetupControls();pollSetup();}}
 catch{$('setup-latest-notice').textContent='最新进度读取失败，可打开配置窗口重试。';$('setup-latest-summary').textContent='主机配置 · 暂时无法读取最新任务';}
}

$('setup-latest').addEventListener('toggle',()=>{
  const panel=$('setup-latest');
  panel.querySelector('.setup-detail-hint').textContent=panel.open?'收起详情':'展开详情';
  if(panel.open)loadLatestSetup();
});
function setupEndpoint(){return {ip:$('setup-ip').value.trim(),port:Number($('setup-port').value)};}
function updateSetupControls(){
  $('setup-fields').disabled=setupState.busy||setupState.active;
  $('setup-submit').disabled=setupState.busy||setupState.active||!setupState.fingerprint||!$('setup-ack').checked;
}
function invalidateSetupFingerprint(){setupState.fingerprint=null;setupState.endpoint=null;$('setup-ack').checked=false;$('setup-verification').hidden=true;$('setup-fingerprint-value').textContent='';updateSetupControls();}
for(const id of ['setup-ip','setup-port'])$(id).addEventListener('input',invalidateSetupFingerprint);
$('setup-ack').addEventListener('change',updateSetupControls);
$('setup-open').addEventListener('click',()=>{$('setup-dialog').showModal();loadLatestSetup();});
$('setup-dialog').addEventListener('close',()=>{$('setup-password').value='';});
$('setup-fingerprint').addEventListener('click',async()=>{
  if(setupState.busy||setupState.active)return;
  const endpoint=setupEndpoint();
  if(!endpoint.ip||!Number.isInteger(endpoint.port)||endpoint.port<1||endpoint.port>65535){$('setup-status').textContent='请填写主机 IP 和有效 SSH 端口。';return;}
  invalidateSetupFingerprint();setupState.busy=true;updateSetupControls();$('setup-status').textContent='正在读取 SSH 主机指纹…';
  try{const result=await jsonPost('/api/setup/fingerprint',endpoint);if(typeof result.fingerprint!=='string'||!result.fingerprint)throw new Error();setupState.fingerprint=result.fingerprint;setupState.endpoint=endpoint;$('setup-fingerprint-value').textContent=`密钥类型：${result.key_type||'未知'}\n指纹：${result.fingerprint}`;$('setup-verification').hidden=false;$('setup-status').textContent='请核对指纹并确认，再开始配置。';}
  catch(error){$('setup-status').textContent=error.httpStatus?error.message:'无法读取指纹，请检查 IP、端口和 SSH 服务后重试。';}
  finally{setupState.busy=false;updateSetupControls();}
});
async function pollSetup(){
  $('setup-retry').hidden=true;
  try{
    const job=await request('/api/setup/'+encodeURIComponent(setupState.id));
    if(!['running','success','error'].includes(job.status))throw new Error();
    renderSetupJob(job);
    if(job.status==='running'){setTimeout(pollSetup,1500);return;}
    setupState.active=false;invalidateSetupFingerprint();
    if(job.status==='success'){await load();notice('评测主机配置成功，主机列表已刷新。');}
  }catch{$('setup-latest-notice').textContent='进度读取中断，以下为最后一次读取结果。打开配置窗口可重新读取。';$('setup-status').textContent='暂时无法读取任务进度。任务可能仍在运行，请重新读取进度，不要重复提交。';$('setup-retry').hidden=false;}
}
$('setup-retry').addEventListener('click',()=>{if(setupState.id)pollSetup();});
$('setup-form').addEventListener('submit',async event=>{
  event.preventDefault();if(setupState.busy||setupState.active||!setupState.fingerprint||!$('setup-ack').checked)return;
  const endpoint=setupEndpoint();
  if(endpoint.ip!==setupState.endpoint?.ip||endpoint.port!==setupState.endpoint?.port){invalidateSetupFingerprint();return;}
  let payload={...endpoint,username:$('setup-username').value.trim(),password:$('setup-password').value,fingerprint:setupState.fingerprint,root:$('setup-root').value.trim(),host:$('setup-host').value.trim()};
  $('setup-password').value='';setupState.busy=true;setupState.active=true;setupState.id=null;updateSetupControls();$('setup-retry').hidden=true;$('setup-logs').textContent='';$('setup-status').textContent='正在提交配置任务…';
  try{const pending=jsonPost('/api/setup/start',payload);payload.password='';const job=await pending;if(!/^[a-f0-9]{32}$/i.test(job.id||''))throw new Error();setupState.id=job.id;pollSetup();}
  catch(error){
    setupState.active=false;invalidateSetupFingerprint();
    $('setup-status').textContent=error.httpStatus?error.message:'提交未获确认，请重新打开配置窗口查看任务状态。';
  }
  finally{payload.password='';payload=null;setupState.busy=false;updateSetupControls();}
});

loadLatestSetup();
