# HumanoidDojo 结果工作台

本地中文工作台，集中查看多个主机的 HumanoidDojo 运行、模型表现、推理/渲染拓扑、来源证据和持久化备注。只展示真实导入数据；不会生成示例成绩。Python 服务与静态前端不依赖 CDN。

## 本机快速操作

本机目录为 `/home/eai/HumanoidDojo-Results`，网页入口为 [评测任务](http://127.0.0.1:8765/#evaluation-jobs)。本机结果根目录为 `/home/eai/HumanoidDojo-runtime/episodes`。迁移到其他机器请按 [迁移部署说明](MIGRATION.zh-CN.md) 重新登记路径。本次归档为 `HumanoidDojo-Results-migration-20261223-host-setup.tar.gz`，随附同名 `.sha256` 文件。

```sh
cd /home/eai/HumanoidDojo-Results
systemctl --user is-active humanoiddojo-dashboard.service
curl -fsS http://127.0.0.1:8765/api/evaluations | python3 -c 'import json,sys; [print(j["id"],j["status"],j.get("liveness",{}).get("state")) for j in json.load(sys.stdin)]'
```

**双卡内存提醒**　原主机 eai-amd 有两张 RTX 5090、60 GiB RAM 和 2 GiB Swap。Industry 每卡 4 路曾触发系统 OOM，每卡 3 路也发生过中断。本机建议先用每卡 2 路（共 4 路），若可用内存持续下降或 Swap 接近耗尽，降至每卡 1 路。网页推荐主要依据显存，未限制整机内存。新机器先用每卡 1 路短测，结合 `free -h`、`nvidia-smi` 和实际场景再增加并行数。每卡 2 路是本机经验值，不保证所有任务都能稳定运行。

### Linux 用户服务

在工作台根目录操作。先用 `systemctl --user status humanoiddojo-dashboard.service` 查看现有服务。若已经由此服务运行，只需使用下面的重启命令。若前台已有同端口服务，先结束前台服务再切换。请勿同时启动两个工作台操作同一数据库。

```sh
systemctl --user restart humanoiddojo-dashboard.service
systemctl --user status humanoiddojo-dashboard.service --no-pager
journalctl --user -u humanoiddojo-dashboard.service -n 50 -f
```

首次后台启动，或重启机器后提示找不到单元时，在解压得到的 `HumanoidDojo-Results` 目录执行以下命令。需要支持用户服务的 systemd 和 Python 3.10+。没有 systemd 时使用前台命令。

```sh
systemd-run --user --unit=humanoiddojo-dashboard \
  --property=Restart=on-failure --property=RestartSec=5 \
  --property=KillMode=process --property=OOMPolicy=continue \
  --working-directory="$PWD" "$(command -v python3)" dashboard.py \
  --db ./data/results.sqlite3 --inbox ./data/inbox --video-sources ./video-sources.json
```

这是临时用户服务，未设置开机自启。网页进程异常退出时会尝试重启。用 `systemctl --user show humanoiddojo-dashboard.service -p KillMode -p OOMPolicy` 核对 `KillMode=process` 和 `OOMPolicy=continue`。旧服务若使用 `control-group`，重启可能连带终止本机评测，请等批次结束再更换服务。网页重启不会重新提交评测。停止评测请在任务面板二次确认。

### 中断排查

在执行主机运行 `tmux -L dojo-evaluations ls`，默认 tmux socket 可能看不到评测。核对批次目录下的 `state.json`、`runner.log` 和对应运行目录下的 `renderer/kit.log`。若看到 `Detached runner exited before final state`，表示批次进程退出时未写完终态。日志为空时也应核对系统事件，不能仅凭此消息判定 OOM。

```sh
journalctl -k --since "30 minutes ago" | grep -Ei 'out of memory|oom-kill|killed process|NVRM'
journalctl --user -u humanoiddojo-dashboard.service --since "30 minutes ago" --no-pager
```

## 启动与主动拉取

迁移包可直接复制到另一台机器，已有成绩和备注随 SQLite 快照保留。完整的新机器启动、SSH 初次连接、源目录设置、视频及备份步骤见 [迁移部署说明](MIGRATION.zh-CN.md)。需要 Python 3.10+；远端拉取另需 OpenSSH 客户端。

在本目录运行：

```sh
python3 dashboard.py --inbox ./data/inbox --video-sources ./video-sources.json
```

打开 [http://127.0.0.1:8765](http://127.0.0.1:8765)。服务仅绑定回环地址，默认数据库为 `data/results.sqlite3`。这是内部本地使用方式，不包含公网部署或定时任务。优先使用界面的“从主机拉取”：服务根据可信本地配置连接评测主机，选择“仅拉取结果”或“结果 + 视频”，完成后自动更新成绩。无需人工导出或上传文件。

可直接在“主机与执行拓扑 → 添加主机”中保存稳定主机标识、绝对结果根目录与已有 SSH 别名；本地结果源的 SSH 留空。配置保存到服务使用的 `pull-sources.json` 并立即生效。也可把 `pull-sources.example.json` 复制为 `pull-sources.json` 后编辑。确认 `ssh -o BatchMode=yes <别名> python3 --version` 正常，首次连接需核对并信任主机指纹；密钥和 SSH 配置留在 `~/.ssh/`，不要写进 JSON。默认自动读取工作台目录的 `pull-sources.json`，也可显式指定：

```sh
python3 dashboard.py --inbox ./data/inbox --video-sources ./video-sources.json --pull-sources ./pull-sources.json
```

`root` 是评测结果根目录，不是集中工作台目录；SSH 别名仅用于连接。集中主机、结果来源主机、渲染主机和推理主机可以不同，`renderer_host` / `inference_host` 应填写实际角色。新机器必须重新配置它自己的 SSH 与实际拉取源；迁移包不包含当前机器的实际源配置或凭证。

## 在界面启动评测

“添加主机”中的“配置远程评测”是可选项；只拉取已有结果时无需开启。开启后填写评测主机上的 Benchmark 仓库绝对路径、Main 评测配置文件，以及至少一个模型：模型标识、检查点绝对路径，另填内置 `preset` 或自定义 `model_config`（`model.json` 绝对路径）。若两者都填写，使用 `model_config`。可指定该模型已有的 `policy_python`；可选 Vulkan ICD 仅传给该主机的评测子进程。

评测主机需事先安装官方 Main CLI、仿真/渲染依赖、模型后端及相应 Python 环境，并准备有效配置和权重。工作台不会安装这些依赖，也不会改变既有物理或运行时配置。SSH 免密可用性需在界面外按上述命令验证；添加主机成功仅表示配置已保存。

点击页首“启动评测”，选择主机、该主机已配置模型，并按希望的执行顺序勾选多个 Main 任务；取消再勾选会把该任务移到队尾。刷新该主机的真实 GPU 清单后，选择一个或多个物理 GPU。清单显示物理索引、型号、UUID、PCI 地址与显存；索引是主机的 `nvidia-smi` 物理索引，不是浏览器所在机器或模型环境中重编号后的 CUDA 索引。主机切换后必须重新读取清单和选择 GPU，不能沿用旧主机的设备选择。

任务按勾选顺序分配给所选 GPU。每张卡一次领取一个任务，完成后继续领取队列中的下一项。使用官方冻结模式和受支持的 Pi05 适配器时，可在启动表单选择每卡同时运行 1–4 个 Episode。选多路时，每张卡在同一任务内共享一个 Pi05 进程，MuJoCo 和 Isaac 渲染按 Episode 独立运行。并行上限取决于所选路数和每项任务的 Episode 数。自由测试和其他模型使用单路。

刷新 GPU 清单会读取执行主机当前已用和空闲显存。RTX 5090 的 Pi05 建议值基于 H01 短跑实测峰值，并预留显存余量。选了多张卡时，界面使用所选卡中最低的建议值。其他卡型显示显存数据，由操作者选择路数。建议值会随显存变化，场景大小和外部进程也会影响实际峰值。

单项失败会保留原因与日志，后续任务继续处理。同一来源主机同一工作台只接受一个活跃批次。来源端持有物理 GPU 文件锁，同一结果根目录的协作评测会避开已锁定的设备。外部进程的占用计入显存快照，执行途中可能变化。

评测自己的 Pi05 时，先选择执行主机和参考 Pi05，再点「添加模型版本」。输入新的模型标识和该主机上的检查点绝对路径，可复用参考模型的适配器、预处理和 Python 设置。若自训模型另有导出的配置，可在模型注册 API 使用 `model_config` 指向其 `model.json`。

启动表单的「模型版本备注」可填写训练步数、配方或实验标签，例如 `自训 Pi05 · step 40000`。版本文字会随运行采集，同时保留独立的实验备注。模型对比和榜单根据实际检查点哈希分组。对照两份权重时，可选择相同任务、官方冻结状态和 Episode 数，按相同槽位查看判定及阶段得分。

选择官方冻结模式并勾选「补齐官方槽位」时，工作台会逐个检查所选任务的 20 个槽位。覆盖率按同一执行主机、实际检查点、参考种子和冻结状态计算，只统计已有成功或失败判定的官方运行。任务面板会列出已覆盖和此次安排的槽位。已覆盖全部 20 个槽位的任务会直接完成。

初始化默认选择“官方固定初始状态”：每项任务使用公开任务 ID 对应的 20 个冻结状态槽位（00–19），默认完整执行 20 个 Episode，固定每个 Episode 180 仿真秒。可减少到 1–20 个 Episode；此时按顺序使用前 N 个槽位，不是重新随机抽样，也不是完整 20 槽位评测。选择“自由随机初始化”后，每个 Episode 生成新的随机状态，默认 1 个 Episode、180 秒，可设 1–20 个 Episode 和 0.02–180 秒（步进 0.02）。这些设置应用到每一项任务。任务选择、API 和结果保留 H01 / O01 / R01 / I01 等公开 ID，不使用内部场景名替代。提交前填写的备注会保存到所有实际导入运行的集中 SQLite 记录，后续仍可在详情修改。每项任务使用独立输出目录，普通拉取与评测完成后的自动导入沿用同一记录身份，避免重复成绩。提交成功后启动窗口关闭，页面转到侧栏独立的“评测任务”面板。该面板持续读取活跃与历史批次，展示 tmux 会话名、每项任务/GPU、完成数量、状态与日志；执行主机若提供当前 Episode 进度或指标则显示原值，不补造指标。执行完成不等于任务成功，实际判定以导入证据为准。批次状态与来源信息持久保存在当前 SQLite，刷新或重新打开网页可继续读取，工作台服务重启后重新核验来源任务；不会自动重新提交整个批次。来源不可达时显示“状态未知”及最近核验时间，保留上次证据并重试，不将断线当作完成。

实际执行主机（包括本机源）必须事先安装 `tmux`。每个批次在来源主机专用 tmux socket `dojo-evaluations` 下创建命名会话 `dojo-<批次 id>`，任务文件位于结果根的 `.dojo-evaluations/<id>`，任务输出使用独立 `evaluation-<id>[-N]` 目录。长任务不依赖浏览器、SSH 连接或工作台服务持续在线；这些连接关闭或服务重启后，来源主机尚存活的 tmux 任务仍可继续。来源主机重启、tmux 服务被杀或模型进程故障仍可能中断任务；不会承诺自动重跑。迁移到新机器只能凭保留的数据库、相同可信源配置和可达的原执行主机恢复监控，迁移包不会搬走活跃 tmux 进程。

“评测任务”会自动检查执行主机专用 tmux 会话和对应批次的 Linux 主进程。点击“立即核验”可手动请求一次检查（`POST /api/evaluations/<id>/check`，请求体 `{}`）。检测时间、进程数和会话状态显示在批次详情中。进程存活仅说明批次主进程存在，是否仍在推进需结合 Episode 和控制步数判断。超过 30 秒未取得新检测结果时，界面提示核验已过期。主机失联时显示存活未知并重试。确认主进程意外退出的批次进入历史记录，未执行的任务跳过，评测不会自动重启。

在“评测任务”中点击“停止批次…”只展开确认，点击“确认停止此批次”后才发送停止请求。来源侧停止派发排队任务，并请求正在运行的官方 CLI 清理本批次进程；界面先显示“正在停止”，最多可能需要约 120 秒等待清理，确认结束后才显示“已停止”。已完成且可核验的结果保留并可导入；停止不会删除成绩、权重或其他批次。来源失联或停止请求失败会显示错误/未知，不能据此断言 GPU 已释放；恢复连接后重新核验。

**单个 Episode 异常的处理**

仿真运行报错时，调度器会用同一个官方槽位再试一次。第二次仍报错就跳过，继续其余 Episode。正常评分为 `FAILURE` 的结果直接计分，手动停止不会触发重试。共享模型服务退出等整批故障仍会中断执行。自由测试使用随机初始状态，不保证重试时的初始状态相同。

工作台按条校验结果，保留已通过校验的成绩和原始尝试日志。未完成的槽位不计入成功率分母。官方评测如有缺口，可以选择原主机和同一权重，勾选“补测到所有官方配置”后重新提交，只运行缺失槽位。调度器更新在新建批次时生效。

显式选择物理 GPU 当前支持官方 Main 的 `conda` 后端。CUDA 使用 PCI 顺序，渲染设备还需与 Kit/Vulkan 的实际 UUID 对应；不能只凭两个 API 中相同的数字认定是同一张卡。工作台核验每次结果的 Kit 设备证据，仅将通过核验的记录写入 GPU 收据。证据缺失或不匹配的记录保留在来源主机供排查。之后的普通拉取也会跳过没有有效收据的原始记录。运行详情的证据包含已核验的物理设备标识。旧客户端的单任务请求仍可使用配置中的原有设备设置。

以下仅为 API 请求体示例，替换为实际配置后由本地可信客户端使用：

```text
POST /api/hosts
{"id":"renderer-a","root":"/srv/dojo/results","ssh":"dojo-renderer-a","benchmark":"/srv/HumanoidDojo-Benchmark","evaluation":{"config":"/srv/dojo/main.json","models":{"policy-a":{"checkpoint":"/srv/models/policy-a","model_config":"/srv/models/policy-a/model.json"}}}}

POST /api/host-models
{"host":"renderer-a","id":"pi05-custom","base_model":"policy-a","checkpoint":"/srv/models/pi05-custom/checkpoints/40000"}

GET /api/evaluations/gpus?host=renderer-a&model=policy-a

POST /api/evaluation-launches
{"host":"renderer-a","model":"pi05-custom","tasks":["H03","H01","H02"],"gpus":[0,1],"initialization":"official","episodes":20,"max_seconds":180,"parallelism":2,"model_version":"自训 Pi05 · step 40000","note":"本批评测的观察点"}

GET /api/evaluations

GET /api/evaluations/<任务返回的 id>

POST /api/evaluations/<任务返回的 id>/stop
{}
```

启动使用独立的 `POST /api/evaluation-launches`（接受后返回 HTTP 202、批次对象，并通过 `Location: /api/evaluations/<id>` 指向该批次的进度资源）；进度由只读 `GET /api/evaluations` / `GET /api/evaluations/<id>` 获取，停止使用对应 `/stop` 端点。顶部“启动评测”只负责选择与提交，侧栏“评测任务”负责查看与停止。

`initialization` 接受 `official`（默认）或 `random`。`official` 未传 `episodes` 时使用 20，`max_seconds` 固定为 180；`episodes: N` 使用槽位 00 至 N−1。`random` 默认 1 个 Episode、180 秒，支持上述自由设置。两种模式结果分别保留 `official_frozen_slots` 与 `fresh_spatial_randomization` 初始化身份，不应合并为同条件成绩。

`fill_missing_slots: true` 可用于官方冻结模式，目标为每个所选任务的 20 个槽位。任务状态中的 `covered_slots` 和 `scheduled_slots` 分别表示已有有效结果和本次安排的编号。

`parallelism` 接受 1–4，默认 1。多路需要显式选择 GPU，并使用支持共享进程的 Pi05 官方冻结模式。GPU 清单可传入 `model` 来查询当前模型的并行能力和各卡建议。评测任务面板显示每个活跃 Episode 的槽位和进度，停止批次时统一清理该批次的仿真、渲染和策略进程。

`tasks` 与 `gpus` 都必须是非空且无重复的数组；任务顺序就是 FIFO 领取顺序，GPU 值必须来自当前主机清单。`tasks` 必须搭配 `gpus`。响应中的 `task_results` 按所选任务顺序保存每项状态、实际 GPU、输出目录、导入数量与错误，`workers` 保存每张 GPU 的当前状态；`GET /api/evaluations` 列出当前服务保留的批次，按 id 查询单个批次。`tmux_session` 是来源命名会话，`progress` 在来源有数据时提供当前进度；停止端点只接受空 JSON 对象 `{}`，结束后的重复停止返回最终状态。兼容旧请求可改用 `"task":"H01"` 并省略 `tasks` / `gpus`，不能同时提交 `task` 和 `tasks`。所有请求仅引用本地可信主机/模型注册项，不接受任意命令或检查点路径。

## 官方初始状态与复现实验边界

新启动的官方模式批次保留参考运行时的策略采样主种子 `20261201`，并在记录中保存 `policy_seed_mode=reference_master_seed`。冻结场景仍按槽位加载和校验。历史未记录策略种子模式的批次会单独显示。评测任务栏显示正在运行的任务和当前 Episode。每项任务结果入库后，页面自动刷新成绩。

固定状态模式使用工作台的隔离执行包装器，适配 Benchmark 固定提交 `4ff6e0e9dda2a20cf4fe0cf493621d03de362947`；该提交原有 Main CLI 自身仍默认生成随机初始状态。执行主机必须安装 Git，使用该精确提交的 Benchmark checkout，并保持受核验的已跟踪评测源码干净，同时具备已准备的官方 Main full40 冻结状态及控制器/运行时资源；当前固定状态执行仅支持 `conda` 后端。`frozen_evaluate.py` 随完整工作台部署，SSH 执行时自动暂存到来源任务目录，无需修改 Benchmark 仓库。缺少资源、受核验的源码被修改或版本不匹配时明确报错，不会改成随机初始化继续运行。工作台和迁移包不会安装这些评测资源。

命令行用 `frozen_evaluate.py … run … --frozen-slots 6` 可单独补测官方槽位 06。也可传入多个互不重复的槽位编号，范围为 0–19，评测轮数按指定槽位数计算。H08 的抓取辅助会修改 MuJoCo 约束，回放需读取 `simulation/trajectory/physical` 下包含动态物理状态的 50 Hz 归档。普通 `states.npz` 只保留积分状态。参考运行时首次构建原生快照模块时需要 C++17 编译器。

使用官方冻结状态只对齐初始化条件，不能据此称为论文正式复现，也不会自动标记 `formal_baseline=true`。完整对齐还需核验协议、观察、评分、模型/检查点、运行时与其他基准条件；减少槽位数或使用较短随机时限只表示所选子集或诊断。两种模式不会改写已有运行、活跃批次或历史初始化身份。

## 180 秒的依据与模型加载

本节核对的是本机 `/home/eai/HumanoidDojo-Benchmark` 的固定提交 `4ff6e0e9dda2a20cf4fe0cf493621d03de362947`，仅针对该版本的 **Main**。仓库入口 `evaluate.py` 转入 `portable/evaluation/evaluate.py`：`--max-seconds` 默认 180，`core.py` 的 `validate_deadline` 限制 `(0, 180]` 且对齐 50 Hz 控制步。因此 180 秒是此官方仓库版本 Main 的默认值和上限，等于最多 9,000 个控制步，不是所有套件或所有版本的通用规定。

这是单个 Episode 的**仿真时间预算**，不是现实中等 3 分钟。原有 outcome/在线监控仍掌握终止权，成功、失败或错误可能提前结束；局部阶段分数本身不控制停止。墙钟耗时受模型推理、渲染、加载等影响；CLI 的 `--wall-timeout` 默认 3,600 秒，是另一个故障保护时限，工作台调用时会另行传入自己的执行超时。结果中的 `max_seconds`、实际仿真时长、墙钟时长应分别阅读。依据还包括 `portable/evaluation/stage_observer.py`、`formal_scoring.py` 与 `simulation_worker.py`。

### 模型文件放在哪里

本机统一使用 `/home/eai/HumanoidDojo-runtime/models/<模型架构>/<训练实验>/<训练步数>/`。第一组自训 π0.5 请将训练输出的完整步数目录放到 `/home/eai/HumanoidDojo-runtime/models/pi05/self-v1/` 下。网页“添加模型版本”填写实际步数目录的绝对路径，例如 `/home/eai/HumanoidDojo-runtime/models/pi05/self-v1/40000`。官方权重入口为 `pi05/official-apartment/40000`。详见[本机模型目录说明](../HumanoidDojo-runtime/models/README.md)（仅本机，迁移时需独立准备权重）。

文件放在**实际执行评测的主机**上，集中工作台通过本地进程或 SSH 调用该主机的 CLI。注册配置中的 `benchmark`、`evaluation.config`、模型的 `checkpoint`、`model_config` 和可选 `policy_python` 都填写该主机上的绝对路径。`root` 专门存结果。推荐按角色组织，例如下面只是部署示意，需换成自己的路径：

```text
/srv/HumanoidDojo-Benchmark/             # 固定版本 CLI、适配器与模型源码
/srv/dojo/main.json                     # 该主机的仿真环境/场景配置
/srv/dojo/models/my-policy/model.json   # 适配器和资源声明
/srv/dojo/models/my-policy/checkpoint/  # 实际完整权重和检查点绑定统计
/srv/dojo/models/tokenizer.model        # 需要时使用的外部资源
/srv/dojo/envs/my-policy/bin/python     # 已安装模型后端的 Python
/srv/dojo/results/                      # 与模型分开的结果根目录
```

工作台不要求把模型复制进 Results 或 Benchmark 仓库；也不会根据模型名称自动寻找或下载权重。注册项的 `preset` 只选择内置适配器，仍必须提供实际 `checkpoint`。自定义 `model_config` 则选择 JSON 中的 `factory`（例如 `pi05:create_policy`）和参数；工作台同时配置二者时优先传 `--model-config`。

`model.json` 中 `resources` 的值必须是当前执行主机上已存在的绝对路径；环境变量中的 tokenizer、库路径、PATH 等也需随部署位置调整。两个特别的相对路径规则是：`source` 相对 **Benchmark 仓库根目录**（不能用绝对路径或 `..`），自定义 `adapter_dir` 相对 **model.json 所在目录**解析。它们都不相对 Results 或启动命令的工作目录。迁移时检查 JSON 的全部路径、环境配置和源码/资源，而不是只改注册表中的一个 `checkpoint`。

检查点根可为真实目录，也可为能在执行主机本地解析到真实目录的符号链接；CLI 先解析根，再校验布局并遍历内容计算哈希。解析后的检查点内部不允许符号链接，不能留下未落地的嵌套链接、Git LFS 指针或指向另一台主机的仓库路径。先把真实权重、配套统计和资源完整落到执行主机。依据：`portable/evaluation/evaluate.py` 的 `model_config` / `snapshot_checkpoint` 与 `checkpoint_layout.py`。

### 当前本机 pi05 的真实例子

当前注册的检查点是 `/home/eai/HumanoidDojo-runtime/policy/pi05-export/checkpoint`，模型配置是 `/home/eai/HumanoidDojo-runtime/policy/pi05-export/model.json`，主机配置是 `/home/eai/HumanoidDojo-runtime/rtx-eval.json`。检查点根目前是本地符号链接，指向 `/home/eai/HumanoidDojo-runtime/policy/apartment-pi05/source/apartment_v3_20261130/H01_H10/train40k_batch128_8gpu_q-e710ed35eb3649aa-a1_di-20261104191056-th5g7/checkpoints/40000`。这些是本机实例，不是新主机默认目录，也不代表跨主机推理服务。

该 `model.json` 使用 `factory: pi05:create_policy`、`checkpoint_format: pi05`，`source` 为 `benchmark/sources/models/pi05/external/openpi`，动作频率 50 Hz、horizon 16、state_dim 43，推理参数 `inference_steps: 10`、`max_token_len: 256`。后端 Python 为 `/home/eai/HumanoidDojo-Benchmark/envs/pi05-policy/bin/python`；`resources.tokenizer` 与 `environment.DOJO_TOKENIZER` 均指向 `/home/eai/HumanoidDojo-runtime/policy/paligemma_tokenizer.model`，环境 PATH 也含本机后端目录。移动到新机器时都要核对。

pi05 适配器从检查点的 `params/` 恢复 JAX/Orbax 参数（布局检查要求 `params/_METADATA`），从 `assets/H01_H10/norm_stats.json` 读取该检查点的归一化统计；若存在多个 asset，需用 `parameters.asset_id` 选定唯一项。tokenizer 也是实际加载所需资源。不能只提供孤立权重文件或借用不匹配的统计。具体加载见 `portable/evaluation/adapters/pi05.py`。

### 从注册到实际推理

工作台读取可信注册项，为任务生成独立配置和结果目录，先调用官方 `prepare`，再调用 `evaluate.py run --config ... --checkpoint ... --model-config ...`（或 `--model <preset>`）。`conda` 后端在同一执行主机启动渲染、策略、仿真 worker；`policy_worker.py` 导入 `factory`，把检查点和参数交给适配器，之后通过本机 Unix socket 接收 RGB/状态并返回动作。登记的 `inference_host` 是来源描述，不会自动把策略发到该名称对应的另一台机器。

模型 Python 优先级为：注册项 `policy_python`（转为 CLI `--policy-python`）→ `model.json.policy_python` → 主机评测配置的 `policy_python` → Benchmark 的 `envs/<checkpoint_format 或模型名的小写>/bin/python`。`execution.py` 负责选择现有解释器；无需每次运行重新安装包，但目标解释器必须事先装好兼容后端与依赖。

先在执行主机按实际文件检查，以下命令使用上述**当前本机**路径：

```sh
cd /home/eai/HumanoidDojo-Benchmark
python3 evaluate.py run --config /home/eai/HumanoidDojo-runtime/rtx-eval.json --model-config /home/eai/HumanoidDojo-runtime/policy/pi05-export/model.json --checkpoint /home/eai/HumanoidDojo-runtime/policy/pi05-export/checkpoint --task H01 --episodes 1 --max-seconds 180 --dry-run
```

`--dry-run` 校验配置、任务、资源、检查点布局与哈希及解释器/环境身份，不启动实际 GPU 推理，也不证明模型一定可运行或任务成功。实际运行前还需 `prepare` 对应任务；工作台会执行此步骤。使用内置适配器时改为 `--model <preset>`，并显式传入实际权重、适配器需要的资源和适用的 `--policy-python`。特别注意：固定版本的 pi05 preset 默认 `environment.DOJO_TOKENIZER` 是 `/xr/pretrained/paligemma-3b-pt-224/tokenizer.model`，执行时映射到 `<reference_runtime>/runtime/xr1-assets/pretrained/paligemma-3b-pt-224/tokenizer.model`；单独传 `--resource tokenizer=...` 不会改写此环境变量。pi05 使用其他 tokenizer 位置时，建议采用自定义 `model.json`，明确设置 `environment.DOJO_TOKENIZER`，如上述本机实例。

`evaluate.py export` 只适用于该 CLI 支持的原生训练输出及 `humanoiddojo-native-training-checkpoint-v1` 清单，不是任意模型权重转换器。已有适配器兼容的完整检查点可直接走 `run --checkpoint ...`；自定义模型需准备相符的适配器/`model.json` 与资源。以上事实以固定提交的 `portable/evaluation/evaluate.py`、`core.py`、`execution.py`、`policy_worker.py`、`checkpoint_layout.py` 和 `adapters/` 为准。

## 删除记录与来源回收

可在单条运行详情删除，也可勾选多条后批量处理；表头全选仅选择当前筛选结果，单批最多 100 条。先选择范围并“预览记录与来源”，核对真实记录、主机和来源路径，再勾选确认并提交。预览不执行删除，服务端确认令牌单次使用且 120 秒后失效；每条失败原因与处理结果分别展示。

“仅从本地工作台删除”会从工作台隐藏该记录及关联备注、指标与视频入口，并保留删除标记（tombstone），抑制后续拉取或重复导入同一记录；来源文件保持原样，本地缓存文件不因隐藏记录而被物理清除。“同时移入来源主机 `.dojo-trash`”还会把核验通过的来源运行目录移动到该主机结果根下的回收位置，可以由管理员从返回的 `trash_path` 恢复文件；文件恢复不会自动撤销工作台的删除标记。来源无法验证、正在使用或不适合移动时，该条会报错，不伪报成功。

```text
POST /api/deletions/preview
{"ids":[123,124],"scope":"registry"}

POST /api/deletions/confirm
{"token":"预览响应中的 token"}
```

`scope` 可为 `registry` 或 `source`。数据库外的旧导出 JSON、既有迁移包与其他备份不会被回溯修改或删除；它们仍保留当时的数据。部署代码需一并携带 `pull_sources.py`、`eval_jobs.py`、`evaluation_ops.py`、`eval_detached.py`、`frozen_evaluate.py`、`deletion_ops.py` 与当前静态网页，不能只替换 `dashboard.py`。

## 手工导入兼容方式

浏览器“导入实验”仍接受 `humanoiddojo-results-v1` JSON 结果包，也可以一次性导入：

```sh
python3 dashboard.py --import-bundle ./results.json
python3 dashboard.py --import-bundle ./results.json --serve --inbox ./data/inbox
```

每台评测主机保留固定评测根目录和稳定的 `--host` 标签。运行键相对根目录生成；改变根目录或标签会影响记录身份。导出只收集紧凑元数据、证据清单和视频描述，不会自动传输视频：

```sh
python3 collector.py export --root /absolute/evaluation-root --host renderer-a --renderer-host renderer-a --inference-host policy-b --output ./results.json
```

`--renderer-host`、`--inference-host` 应填写实际执行角色；它们不意味着该主机一定是当前导出主机。可用 `--benchmark /absolute/HumanoidDojo` 补充任务名与场景映射。采集器保留协议、观察版本、初始化、检查点、耗时、策略调用、GPU 采样峰值等已有字段，缺失值保持缺失。

## 旧有 inbox 推送（可选）

主动拉取已覆盖常用多主机场景；若已有导出流水线，仍可继续使用 inbox。服务每约 3 秒扫描 inbox 中完成写入的 JSON 文件。先通过已配置并信任的 SSH 别名传到同一 inbox 的 `.partial` 文件，再原子重命名为 `.json`，防止读取半个文件。每次上传使用独立文件名，避免同一主机的并发传输覆盖临时文件。例如在评测主机上，将下列 `results-center` 和绝对路径替换为你自己的既有配置：

```sh
upload_tag=$(date -u +%Y%m%dT%H%M%SZ)-$$
scp ./results.json "results-center:/absolute/HumanoidDojo-Results/data/inbox/renderer-a-${upload_tag}.partial" &&
ssh results-center "mv /absolute/HumanoidDojo-Results/data/inbox/renderer-a-${upload_tag}.partial /absolute/HumanoidDojo-Results/data/inbox/renderer-a-${upload_tag}.json"
```

同一个主机标签与运行键用于识别既有运行；重复导入不会重置人工备注。导入异常可查看服务终端及界面反馈。导出端应先完成本地导出，再发送快照；无需同步完整评测目录。

## 如何读成绩

- **Main** 按 Apartment / Office / Retail / Industry（H / O / R / I）组织。保留局部 stage/outcome 的 PS、判定和证据范围；单次局部结果不能解释成官方完整基准成绩。
- **Dex / Tac** 分开展示，并保留 gripper 等实际存在的变体。诊断阶段分数、阶段成功信号与正式任务 SR 有不同含义；采集器不会把阶段信号直接升级成正式成功。
- **Real** 的软件执行或采集完成不代表任务成功。自动采集默认待判定、无 PS；需要明确的、经过核验的规范结果包才能补充任务结论。
- **待判定** 不等于失败。SR 为成功次数除以明确判定的次数；运行错误单列，未判定不进入分母。PS 显示有值样本的均值、范围与样本量，不等同于 SR。缺失指标显示 `—`。

总览榜单基于已观测到的真实记录；覆盖率不代表完成了完整官方评测，局部阶段结果保留局部范围。同条件排名在同一套件与完整评测配置组内，使用所有有已判定结果模型的共同任务，每任务成功率等权平均。无已判定结果的模型保留展示，但不参加任务交集；只有一个已判定模型或没有共同任务时不产生名次。

模型对比须指定任务和完整的条件组：套件、场景、变体、任务、协议、仿真时限、观察版本、初始化及已有评测范围/证据类别保持一致；代码提交、阶段、规则版本、正式基线标识也用于隔离不同记录。缺少必要条件的记录可查看但不汇总。模型按 **模型名 + 检查点 + 执行主机/拓扑** 分列，防止同名不同权重或不同执行环境混合。墙钟时间和延迟是运行性能指标。吞吐量分别展示策略调用 / 墙钟秒，以及模拟秒 / 墙钟秒；后者仅使用同时具有仿真与墙钟时间的同一批运行求和计算。

## 可选视频

视频发现每次运行最多保留 20 个描述，仅支持 MP4 / WebM、单文件不超过 256 MiB，以及可移植的 ASCII 相对路径名。超限或不兼容文件会被跳过，不阻塞结果导出。

未配置视频源时，运行记录和备注仍完整可用。点击某次运行，在“运行视频”中主动拉取或播放；加载总览不会下载视频。已有视频按该运行真实判定标记，不会补造成功/失败样本。

创建可信的 `video-sources.json`，键必须匹配导出时稳定的 `--host`。`root` 是当时导出评测根目录对应的视频根；本地相对路径以配置文件所在目录为基准，远端路径必须绝对；视频描述中的相对路径会在此根目录下解析。`ssh` 可省略以读取服务机器本地目录，或使用已配置的 SSH 别名读取远端目录：

```json
{
  "renderer-a": {"root": "/absolute/evaluation-root", "ssh": "renderer-a"},
  "local-runs": {"root": "/absolute/local-evaluation-root"}
}
```

```sh
python3 dashboard.py --inbox ./data/inbox --video-sources ./video-sources.json
```

配置中不写密码、私钥或命令；SSH 身份与 known_hosts 由现有 SSH 配置管理。远端根目录使用普通绝对 POSIX 路径。按需拉取的视频缓存在数据库同级的 `videos/`，播放支持 Range 请求；文件缺失、格式不支持或传输失败会显示反馈。迁移快照的可见运行、删除标记及视频数量以本次 `migration-manifest.json` 为准；仅对 manifest 列明包含且对应可见记录的视频提供离线预览。新机器上的远端可达性需用其自己的 SSH 配置验证。视频来自导出记录的 host；渲染角色仍以详情中的 renderer provenance 为准，不能仅凭来源主机推断。

## 备注与备份

备注通过运行详情保存进 SQLite，刷新和重新导入后保留。跨机分发运行 `python3 make_migration.py --portable-history` 可在线生成一致性 SQLite 快照、应用和便携视频迁移包；具体命令见 [迁移部署说明](MIGRATION.zh-CN.md)。若手工复制整个 `data/`（包括数据库与可选视频缓存），请先停止服务，并保留自己的源配置和原始结果包。恢复后使用同一 `--db` 路径启动。不要在数据库写入期间仅复制主文件，以免遗漏 SQLite 的事务文件。

跨机快照仅保留已同步的终态批次，并移除批次保存的来源配置。已入库成绩和备注仍会保留。不加 `--portable-history` 的完整备份会保留活跃任务及其来源配置，适合同一可信环境恢复。日志、备注和证据仍可能包含主机名及绝对路径，请仅向可信人员分发。

## 一键配置评测主机

在“主机与执行拓扑”点“一键配置评测主机”。填写 IP、SSH 端口（默认 22）、用户名和密码，按需填写主机标识和远端安装父目录。先读取 SSH 指纹，通过可信渠道核对对应类型的主机公钥，再勾选确认并点“开始配置”。例如在目标机控制台用 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 核对 Ed25519 指纹。密码只在本机回环网页提交，跨机器访问工作台请使用 SSH 隧道。请勿把密码写入聊天、URL、备注或配置。

工作台需要 OpenSSH、Git、rsync 和服务 Python 的 Paramiko（Ubuntu 软件包 `python3-paramiko`）。本地模板默认使用工作台同级的 `HumanoidDojo-Benchmark` 与 `HumanoidDojo-runtime`，可通过服务环境变量 `DOJO_SETUP_BENCHMARK` 和 `DOJO_SETUP_RUNTIME` 指定本机可工作的对应目录。包含固定 Git 提交、三个 Conda 环境、full40、XR1 控制器、tokenizer 和 Apartment π0.5 原始导出。请仅向获准使用这些资源的主机部署。

目标机需为兼容本机运行库的 Linux x86_64，提供 Python 3.10+、Git、rsync、tmux、可用的 NVIDIA 驱动及 Vulkan ICD。需支持 SSH 密码和公钥登录。脚本以指定账号运行，不提权、不改系统软件。首次同步约 45 GiB，预留至少 55 GiB 和额外评测空间。父目录留空时使用远端家目录。脚本在父目录下建立 `HumanoidDojo-Managed/`，其中 `benchmark/` 放固定版本代码和运行环境，`runtime/` 放场景和评测配置，`results/` 存放结果。不会复制本机历史评测目录。

工作台在 `~/.ssh/dojo-managed/<别名>/` 保存专用私钥、指纹和连接配置，在目标账号的 `~/.ssh/authorized_keys` 追加带 restrict 的专用公钥。不会改写已有 SSH 配置。该密钥允许以目标账号执行评测命令，请使用权限合适的账号。失败后已安装的公钥和已传文件可能保留。重试使用相同主机、账号和目录可复用已传内容。已有评测历史的目录不会被重新部署。撤销访问时请在目标机按专用公钥末尾的 `dojo-auto-...` 标识移除对应行，并妥善处置工作台上的对应密钥。

配置期间可以关闭弹窗，再打开查看最近一次结果。运行时进度保存在工作台服务进程内，请勿在配置中途重启服务。最后一次结束的配置摘要保存在数据库同目录的 `last-setup.json`，不随迁移包分发。验证阶段检查环境、控制器、场景、权重和 H01–H10 dry-run。成功后自动添加主机与 pi05，可直接刷新 GPU 清单。首次正式运行前建议先用单卡单路 H01 验证渲染与推理。失败时按页面提示处理，未通过检查不会注册主机。


### 配置进度和实验记录

“主机与执行拓扑 → 最新主机配置”展开后可查看全部步骤。配置弹窗内也会显示同一张表。传输阶段按 rsync 实际报告的文件进度显示已传量、速度与本步剩余时间，完成后显示平均处理速度。目录会先用 dry-run 统计待传文件，跳过未变化的文件。速度是文件处理速率，续传或增量同步时可能与网卡流量不同。开始扫描、样本不足或长时间没有新计数时，速度或预计时间显示“—”。登录和注册仅显示开始与完成状态，验证按已完成检查项计数。旧任务未记录的速度和耗时保持空白。

点击“实验记录 → 收起记录”隐藏筛选项和明细，点击“展开记录”恢复。折叠不清空当前页筛选或勾选，当前浏览器会记住折叠状态。点击套件导航会重新展开。
