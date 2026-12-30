# 迁移到另一台机器

迁移包是独立的结果工作台，适合复制到另一台 Linux/macOS 主机。需要 Python 3.10 或更高版本；主动读取远端主机需要 OpenSSH 客户端（`ssh`、`scp`），仅展示与拉取结果的集中工作台不需要 pip、GPU、模型或仿真环境；实际执行评测的主机（包括本机源）仍需预装 `tmux`、官方 CLI、仿真/渲染依赖与模型后端。Windows 可在 WSL 中按以下步骤运行。

包内包含应用源码、离线网页、固定版本的 56 项任务目录、SQLite 一致性快照（含已有成绩和人工备注），以及删除标记。可见运行、人工备注、删除标记及视频的实际数量以本次 `migration-manifest.json` 快照为准；不会沿用旧包的固定数量或回放承诺。`migration-manifest.json` 记录快照时间、数量、文件 SHA-256 和包含的视频。不会打包 SSH 配置、密码、私钥、known_hosts、实际拉取配置、模型权重、检查点、轨迹或完整评测目录。原始来源路径保留在数据库中作为证据，换机器后不必存在。

## 1. 复制并启动

把 `.tar.gz` 和同名 `.sha256` 文件传到新机器，进入存放它们的目录：

```sh
sha256sum -c HumanoidDojo-Results-migration-20261223-host-setup.tar.gz.sha256 || exit 1
mkdir dojo-20261223-host-setup && tar -xzf HumanoidDojo-Results-migration-20261223-host-setup.tar.gz -C dojo-20261223-host-setup || exit 1
cd dojo-20261223-host-setup/HumanoidDojo-Results
python3 --version
python3 dashboard.py --db ./data/results.sqlite3 --inbox ./data/inbox --video-sources ./video-sources.json
```

macOS 如没有 `sha256sum`，使用 `shasum -a 256 -c HumanoidDojo-Results-migration-20261223-host-setup.tar.gz.sha256`。在新机器浏览器打开 http://127.0.0.1:8765 。不要解压覆盖已有工作台；先备份或解压到新目录。

快照中的已有记录、备注与删除状态直接可用，无需连接原机器；数量以包内 manifest 为准。只有本次 manifest 列明已包含且对应可见记录的视频才能离线预览，其他视频需配置来源后按需主动拉取；界面不会生成假视频或假成绩，加载总览不下载视频。视频配置中本地相对路径以配置文件所在目录为基准，远端源则需在新机器重新配置。

服务默认只监听本机回环地址。如果工作台部署在集中主机上，从个人电脑建立 SSH 隧道，再在个人电脑浏览器打开该地址：

```sh
ssh -N -L 8765:127.0.0.1:8765 results-center
```

`results-center` 是集中工作台主机的 SSH 别名。它与实际运行仿真/渲染/推理的评测主机是不同角色，不能因为工作台运行在某台机器就把它填成所有结果的执行主机。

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

### 迁移后验收

在工作台目录另开终端，核对清单、SQLite 和网页响应。清单的 `active_runs` 表示可见记录数量，`included_batches` 和 `omitted_batches` 分别表示保留与排除的批次数。

```sh
python3 - <<'CHECK'
import hashlib, json, pathlib, sqlite3, urllib.request
m = json.loads(pathlib.Path("migration-manifest.json").read_text())
for name, digest in m["files"].items():
    if name == "data/results.sqlite3":
        continue
    assert hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest() == digest, name
db = sqlite3.connect("file:data/results.sqlite3?mode=ro", uri=True)
assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
with urllib.request.urlopen("http://127.0.0.1:8765/api/data", timeout=15) as response:
    print("当前可见记录", len(json.load(response)["runs"]), "快照统计", m["database"])
CHECK
```

首次启动后数据库可能被服务更新，因此上述命令检查数据库结构完整性。若要逐文件核对数据库哈希，请在首次启动前进行。核验后再添加主机或拉取新记录。

## 2. 配置从评测主机主动拉取

以下操作在运行工作台的集中主机上执行。先按自己的账号建立 `~/.ssh/config`，示意配置如下；密钥文件留在本机，不放进工作台或迁移包：

```text
Host dojo-renderer-a
    HostName renderer-a.example.internal
    User YOUR_USER
    IdentityFile ~/.ssh/id_ed25519
    IdentitiesOnly yes
```

首次连接时人工核对远端管理员提供的主机指纹，再接受主机密钥。不要关闭主机密钥校验。确认远端有 Python 3.10+，且无交互连接正常；需要启动评测时再验证目标已有 `tmux`（本机源直接运行 `tmux -V`）：

```sh
ssh dojo-renderer-a 'python3 --version'
ssh -o BatchMode=yes dojo-renderer-a 'python3 --version'
ssh -o BatchMode=yes dojo-renderer-a 'tmux -V'
```

若第二条失败，先修复 SSH 登录或密钥代理。工作台使用无交互拉取，不会弹出密码输入框。

推荐在网页“主机与执行拓扑 → 添加主机”中填写稳定主机标识、绝对结果根目录和已有 SSH 别名，本地源 SSH 留空。保存后配置立即生效；它不会创建 SSH 密钥或验证远端模型运行环境，免密登录仍需先在终端验证。也可复制示例并修改实际地址。示例只含虚构远端 SSH 源，便于复制后通过本地路径格式校验；不代表远端可连接。使用前必须换成真实 SSH 别名、结果和模型路径；添加本地源时，其 `root` / `benchmark` 必须是本机已存在目录：

```sh
cp pull-sources.example.json pull-sources.json
```

`pull-sources.json` 的顶层键（如 `renderer-a`）是稳定的来源标签，必须与既有记录的 `host` 相同。`ssh` 是集中主机能够访问的 SSH 别名；本地源省略它。`root` 是**评测主机上保存结果的固定根目录**，例如包含多个运行子目录的 `/srv/humanoiddojo/episodes`，不是集中工作台目录，也不是模型目录。运行标识由相对此根目录的路径生成，请勿随意改变 `root` 或来源标签。远端 `root`、可选 `benchmark` 使用绝对路径。

可选的 `benchmark` 指向评测主机上的基准仓库；不配置也可采集已有结果，集中工作台仍有包内固定任务目录。`renderer_host`、`inference_host` 描述实际执行角色；例如渲染在 `renderer-a`，策略运行在 `policy-b`。不要用 SSH 别名或集中主机名称替代真实拓扑。

```sh
python3 dashboard.py --db ./data/results.sqlite3 --inbox ./data/inbox --video-sources ./video-sources.json --pull-sources ./pull-sources.json
```

在界面中选择配置好的主机，先使用“仅拉取结果”检查新记录。它只收集紧凑结果与元数据，不复制模型、轨迹或视频。需要视频时明确选择“结果 + 视频”；可能耗时并占用更多磁盘。重复导入同一运行会保留已有人工备注；网络或文件错误可在同步状态中查看。新机器上的真实远端拉取取决于本机 SSH、远端权限与目录状态，请先以上述命令验证。

已配置的拉取主机会自动使用 `pull-sources.json` 中的 `root` / `ssh` 作为视频源，单条详情也能按需拉取，无需重复配置。同名拉取源优先于 `video-sources.json`。后者用于自己准备的本地离线视频或未配置主动拉取的其他主机；以下仅为路径示意，不代表迁移包含这些视频：

```json
{
  "offline-host": {"root": "media/offline-host"},
  "renderer-a": {"ssh": "dojo-renderer-a", "root": "/srv/humanoiddojo/episodes"}
}
```

视频 `root` 必须与结果导出时的评测根目录对应；远端源用绝对 POSIX 路径，本地源可用相对配置文件的路径。

## 3. 可选评测与记录删除

当前版本新启动的官方模式批次使用参考运行时策略采样主种子 `20261201`，并记录其策略种子模式。工作台分别展示未记录此模式的历史官方批次。任务栏每次轮询只显示仍在执行的任务进度，单项结果入库后自动刷新成绩。

新机器默认只提供结果展示。若需要从工作台启动评测，在“添加主机”时开启“配置远程评测”，填入该评测主机上已有的 Benchmark 根目录和 Main 评测配置文件绝对路径。为每个可选模型填写稳定标识与检查点绝对路径，并提供内置 `preset` 或自定义 `model.json` 的绝对路径（`model_config`）；同时提供时优先自定义配置。`policy_python` 可指向模型已有后端环境，Vulkan ICD 可仅覆盖评测子进程。权重、模型环境、配置文件及实际主机配置不随迁移包分发，需在目标主机重新准备。所有注册的模型和环境路径都属于实际执行主机，不能填集中工作台上的文件地址；`preset` 仅选适配器，仍需权重。`model.json.resources` 和环境变量里的路径也要重定向，只有 `source` 相对 Benchmark 根、`adapter_dir` 相对模型 JSON 目录解析。完整的推荐目录、当前本机 pi05 实例、Python 优先级与 `--dry-run` 检查见 [README 模型加载说明](README.md#180-秒的依据与模型加载)。

从“启动评测”选择主机与模型，按期望顺序勾选多个 Main 任务，再刷新该主机的真实 GPU 清单并选择一个或多个物理 GPU。任务按选择顺序分配，每项只执行一次；每张所选 GPU 同时最多运行一个官方评测驱动，驱动内部仍有渲染、策略、仿真子进程。完成的设备领取下一项，单项失败后其他任务继续；同一来源主机同一工作台只接受一个活跃批次。主机切换后需要重新加载 GPU 清单。初始化默认“官方固定初始状态”，每项任务按公开 ID 使用冻结槽位 00–19，默认 20 个 Episode、固定每个 Episode 180 仿真秒；减少到 N 个 Episode 时执行前 N 个槽位。可切换“自由随机初始化”，默认 1 个 Episode、180 秒，可设 1–20 个 Episode 及 0.02–180 秒（步进 0.02）。设置应用到每个任务，公开任务 ID 不变。两种模式分别保留 `official_frozen_slots` 和 `fresh_spatial_randomization` 初始化身份，不能混成同条件成绩。固定 Benchmark 提交 `4ff6e0e` 的 Main 默认/上限为每个 Episode 180 仿真秒，即 50 Hz 下最多 9,000 控制步；可提前终止，墙钟超时另计，不应推广为所有套件的统一规范。

**双卡内存提醒**　原主机 eai-amd 有两张 RTX 5090、60 GiB RAM 和 2 GiB Swap。Industry 每卡 4 路曾触发系统 OOM，每卡 3 路也发生过中断。本机建议先用每卡 2 路（共 4 路），若可用内存持续下降或 Swap 接近耗尽，降至每卡 1 路。网页推荐主要依据显存，未限制整机内存。新机器先用每卡 1 路短测，结合 `free -h`、`nvidia-smi` 和实际场景再增加并行数。每卡 2 路是本机经验值，不保证所有任务都能稳定运行。

在“启动评测”里使用“添加模型版本”注册自己的检查点，填写“模型版本备注”记录训练步数或实验标签。榜单按实际检查点哈希分组。选择官方冻结模式并勾选“补齐官方槽位”，会按执行主机、检查点和参考种子等条件跳过已判定的槽位。先同步原主机的新结果，再决定是否补测。

“评测任务”每 3 秒自动检查，活跃批次可点击“立即核验”。执行主机需有 Linux `/proc` 和 tmux。页面分别显示会话、主进程和核验时间。断线显示存活未知，超过 30 秒未更新提示核验已过期。异常中断后已启动项标错，未启动项跳过。主进程存在也可能没有新进度，结合控制步和日志排查。参见 [本机中断排查](README.md#中断排查)。

Pi05 官方冻结模式支持每卡 1–4 路，每张卡在同一任务内共用一个模型进程。启动前刷新 GPU 清单，即可看到已用和空闲显存。RTX 5090 的并行建议基于 H01 实测和显存预留量。多卡选择采用其中最低的建议值，也可以手动选路数。迁移包中的 `experiments/shared_policy/run.py` 与 `shared_policy_worker.py` 会随远程批次自动暂存到执行主机。

官方固定状态通过工作台隔离包装器运行，当前仅支持 `conda`，要求实际执行主机安装 Git，使用精确提交 `4ff6e0e9dda2a20cf4fe0cf493621d03de362947` 的 Benchmark checkout，受核验的已跟踪评测源码保持干净，并备好官方 Main full40 冻结状态以及控制器/运行时资源；迁移包不会包含或安装这些资源。缺失、版本不匹配或受核验文件被修改时明确失败，不回退到随机模式。`frozen_evaluate.py` 需要随完整应用部署，SSH 执行时会自动暂存到来源任务目录，无需修改 Benchmark。原有 Benchmark CLI 自身默认仍是随机初始化。对齐冻结状态不等于完整论文复现，不会自动设置 `formal_baseline=true`；协议、观察、评分、模型与运行环境等条件仍需逐项核对，前 N 槽位仅是子集。已有运行和活跃批次不因新默认值而改变。

**单个 Episode 异常的处理**

仿真运行报错时，调度器会用同一个官方槽位再试一次。第二次仍报错就跳过，继续其余 Episode。正常评分为 `FAILURE` 的结果直接计分，手动停止不会触发重试。共享模型服务退出等整批故障仍会中断执行。自由测试使用随机初始状态，不保证重试时的初始状态相同。

工作台按条校验结果，保留已通过校验的成绩和原始尝试日志。未完成的槽位不计入成功率分母。官方评测如有缺口，可以选择原主机和同一权重，勾选“补测到所有官方配置”后重新提交，只运行缺失槽位。调度器更新在新建批次时生效。

物理 GPU 索引来自评测主机 `nvidia-smi`，并携带 UUID 与 PCI 地址；不能按集中工作台自身设备或 CUDA 重编号选择。显式多 GPU 当前支持官方 Main 的 `conda` 后端，目标机器需要正常的 NVIDIA 驱动、Kit/Vulkan 设备证据和相应环境。工作台验证每项渲染输出的 GPU UUID，逐条验证并仅导入收据中通过校验的记录。验证缺失或失败的原始输出保留诊断，普通拉取也不会绕过收据检查。来源端文件锁限制同一结果根目录内的协作评测；外部手工 GPU 任务需由管理员另行管理。

备注随每项实际收集到的运行保存到集中 SQLite，任务使用独立输出目录和记录身份。提交后启动窗口关闭，侧栏“评测任务”独立显示活跃/历史批次的 tmux 会话名、每项任务与 GPU 状态、日志和错误；来源提供当前 Episode 进度/指标时据实展示。结束后刷新结果；执行结束不等于任务成功。批次状态持久保存在 SQLite，浏览器关闭、SSH 断开或工作台重启不影响仍存活的来源 tmux 任务；重启后恢复核验，不会自动重新提交批次。来源不可达时显示未知并重试，不当作执行完成。迁移前推荐让活跃评测结束并确认记录已导入；迁移包不复制来源进程、原始评测目录、模型和环境。本次跨机快照排除活跃和未同步批次，已入库记录仍保留。原工作台继续管理运行中的任务。来源主机重启或 tmux 被终止不提供自动重跑保证。实际任务运行在来源主机专用 tmux socket `dojo-evaluations` 的 `dojo-<批次 id>` 会话中，任务文件保存在结果根 `.dojo-evaluations/<id>`。在“评测任务”点击停止先展开确认，明确确认后才请求来源停止；排队项不再派发，运行项由官方 CLI 清理，可能需要约 120 秒。确认前不发送停止请求，确认后先显示正在停止；已完成的可核验结果保留，停止不删除记录或其他批次。来源失联时不能把停止请求当作已释放 GPU，需恢复后核验。旧 API 的单 `task` 请求继续兼容。完整配置、GPU 查询及独立启动端点 `POST /api/evaluation-launches`、只读进度端点 `GET /api/evaluations` 和多任务请求体示例见 [README](README.md#在界面启动评测)。

删除支持单条详情或多选记录，表头全选只覆盖当前筛选结果。先预览真实记录与来源，再勾选核对并二次确认；单批最多 100 条，预览令牌 120 秒有效且只能使用一次。仅删除工作台记录会隐藏记录、关联备注、指标与视频入口，保留 tombstone，避免后续拉取或导入重新出现相同记录；本地缓存文件仍可留在磁盘。来源回收模式会额外将可核验的运行目录移到来源主机 `.dojo-trash`，按返回路径可恢复文件；恢复来源文件不自动撤销 tombstone。界面逐条报告实际结果。

删除只作用于当前数据库与明确选定的来源。数据库外既有迁移包、历史导出文件和旧备份仍含快照时的记录和备注。移动到新机器时请使用上文 `-host-setup` 迁移包中的完整应用，并核对 manifest 与校验和。

## 4. 后续备份与再次迁移

推荐用在线备份工具重新生成一致性快照：

```sh
python3 make_migration.py --portable-history
```

该工具使用 SQLite 的 `Connection.backup`，允许服务运行时备份已提交数据，保留备注；不会仅复制一个可能缺少 WAL 事务的数据库主文件。已有输出文件不会被覆盖。默认仅包含可信本地视频源中每个不超过 16 MiB 的 MP4/WebM，可用 `--max-video-mib 64` 修改，或 `--no-videos` 完全省略视频。远端视频与散列命名的视频缓存不会被自动收进包。

实际 `pull-sources.json` 和自己的 SSH 配置需要在新机器上重新设置。若只做整目录备份，请先正常停止服务，再复制整个工作台目录；恢复时使用同一 `--db` 路径，并保留自己的源配置。不要在写入期间只复制 `results.sqlite3` 主文件。

再次迁移时请把第 1 节中的归档名替换为实际生成的文件名。仅限同一可信环境做完整恢复时，可去掉 `--portable-history`，此时 SQLite 会保留批次来源配置和监控信息。两种包都可能包含路径、日志、主机名和个人备注，均应妥善保管。

## 5. 迁移后启用一键配置

新版本的 `setup_host.py` 与 `setup_remote.py` 随工作台迁移。部署模板、专用 SSH 密钥和已注册主机配置不随包迁移。仅展示结果可跳过此节。要自动安装新执行端，请在集中主机准备匹配的完整本机评测栈、OpenSSH、Git、rsync 和 Paramiko，再按 [一键配置评测主机](README.md#一键配置评测主机) 操作。已有执行端可直接使用“添加主机”和新工作台可用的 SSH 别名接入。旧工作台生成的专用别名依赖其本机 SSH 配置，无法仅靠复制数据库恢复。
