# 分角色部署、备份与恢复

`compose.roles.yml` 提供同一镜像的 `init`、`web` 和 `worker` 入口，使用 PostgreSQL schema 37。对应源码版本为 1.1.0b2。此入口需要在目标环境完成联调后再用于现有实例；本地容器链路验证不等于原生客户端、完整业务负载或容量验收。

拓扑为代理、2–3 个 web、1–3 个运行时 worker、1 个 Go 通信服务和 PostgreSQL。`4g` 启用 2 web + 1 worker，`8g` 启用 2 web + 2 worker，`16g` 启用 3 web + 3 worker。web 本地处理权限和执行状态读取，同事私聊、群聊及实时通知的 `/api/im/` 请求由 web 鉴权后直接转发到 Go 服务，不经过专家 worker。其他 HTTP、设备和专家 WebSocket 请求按数据库保存的用户归属转发；不依赖粘性会话，不自动重试 POST。

web 挂载通信身份签名密钥，继续使用原有权限、会话撤销和一次性实时连接票据校验；全局身份后台同步仍只有一个协调者。同事消息不占专家任务或模型槽。两套服务仍共享宿主和数据库，进程分离不能消除整机资源耗尽造成的影响。

worker 按排序后的节点列表和员工用户 ID 分片，同一用户的 Agent、工作区、定时任务、IM 渠道和设备归同一 worker。管理员与全局管理入口归协调节点 `runtime-worker`；全局维护、身份后台投递与源发布仅在该节点运行。其他 worker 轮询共享配置并更新本地已加载实例。所有 worker 共用任务队列、可选的模型并发限制与用量额度。归属节点不可用时请求明确失败，不交给其他节点重做。禁止用 `--scale worker=2` 复制相同节点身份；扩缩容使用下面的停机切换流程。

## 初始化与启动

沿用 [企业部署指南](README.md) 的主机、源码镜像、目录和密钥准备。`compose.roles.yml` 是独立入口，不与 `compose.yml` 合并。已有实例保留全部数据和密钥，不能再次运行 `prepare.py`、`octop init` 或 `init --force`。

1. 1.1.0 与 1.0.x 不兼容。旧版切换前自行停写、保存旧镜像，并用旧版工具备份两库、文件、密钥和旧工作区卷。旧资料在独立的旧版环境恢复。
2. 为空的新版部署运行一次 `prepare.py`。使用新的环境文件、两库和各数据目录，同机另配端口。复用域名时仍需员工重新登录、绑定设备并授权项目。
3. 为本次启动生成独立标识：`python3 -c 'import uuid; print(uuid.uuid4().hex)'`。将结果保存为现有私有环境文件中的 `OCTOP_WORKER_BOOT`，不修改其他密钥。worker 被停止后必须先核实旧代次，再使用新的标识重建。
4. 在源码根目录执行以下命令。示例选用 `4g`；更换档位时，每条命令使用同一档位文件。三档限额均不承诺容量，环境文件需要引用同次构建的基础、应用和 Go 镜像。

```sh
sudo docker compose --env-file /etc/octop.env --env-file docker/enterprise/profiles/4g.env -f docker/enterprise/compose.roles.yml config -q
sudo docker compose --env-file /etc/octop.env --env-file docker/enterprise/profiles/4g.env -f docker/enterprise/compose.roles.yml build
sudo docker compose --env-file /etc/octop.env --env-file docker/enterprise/profiles/4g.env -f docker/enterprise/compose.roles.yml up -d --wait postgres
sudo docker compose --env-file /etc/octop.env --env-file docker/enterprise/profiles/4g.env -f docker/enterprise/compose.roles.yml run --rm --no-deps communication --migrate
sudo docker compose --env-file /etc/octop.env --env-file docker/enterprise/profiles/4g.env -f docker/enterprise/compose.roles.yml up -d --wait
```

全新实例需要在上面的 `up -d --wait` 之前，按原指南交互创建一次管理员：将原 `octop init` 命令的 Compose 服务名改为 `initialize` 即可。Compose 启动依赖中的初始化角色执行主库及共享检查点迁移、保留或首次生成 JWT、安装插件依赖及保存拓扑和全局限额，成功退出后才启动 worker/web；不需要再手动运行一遍初始化角色。初始化锁避免并发建表/索引冲突。web/worker 校验初始化标记；每个旧 worker 都必须有停止证明，否则初始化拒绝执行。

入口默认绑定宿主 `127.0.0.1:8088`。宿主 HTTPS 代理按 [Nginx 示例](nginx.conf.example) 保留外部主机名和端口，写入员工地址和 HTTPS 协议。内置 edge 默认接受来自宿主桥接网关的这些信息。直接向局域网开放端口时，edge 默认使用连接对端的地址；若由另一台机器终止 HTTPS，在私有环境文件的 `OCTOP_INGRESS_PROXY_IP` 填写该代理连接 edge 时实际使用的源 IP。

`OCTOP_PROXY_NET_PREFIX` 指定本安装独占的代理网段。edge 使用末段 `.2`，Web 节点使用 `.3`、`.4` 和 `.5`。Web 将已确认的员工地址、协议和外部端口传给 Worker，供登录限流与实时连接使用。Worker 自动信任这三个 Web 地址。

`edge` 默认上传体上限为 `OCTOP_MAX_BODY_SIZE=50m`（覆盖通信 50 MiB 媒体上传），调大 `OCTOP_MAX_UPLOAD_MB` 时可同步调大该项。worker 内部固定使用 HTTP，不继承旧单体的 TLS 监听配置。web 与 worker 均以无特权用户运行，均不挂载 `/var/run/docker.sock`；web 挂载的数据目录保持只读。

```sh
curl -fsS http://127.0.0.1:8088/api/health/ready
sudo docker compose --env-file /etc/octop.env --env-file docker/enterprise/profiles/4g.env -f docker/enterprise/compose.roles.yml ps
```

web 就绪检查同时核对自身启动代次、数据库租约和运行时主节点。worker 额外检查数据库、执行租约与通信服务状态。

## 候选资源限制

| 档位 | web / worker 数量 | 服务器任务 / 默认模型并发 | 全局任务排队上限 | web 数据库池（每个） | worker 池（每个） | Go 池 | 默认线程池（web / worker） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 4g | 2 / 1 | 2 / 不限制 | 128 | 2 | 4 | 8 | 4 / 8 |
| 8g | 2 / 2 | 4 / 不限制 | 256 | 3 | 6 | 12 | 4 / 12 |
| 16g | 3 / 3 | 8 / 不限制 | 512 | 4 | 8 | 16 | 4 / 16 |

模型请求默认没有 Octop 全局并发上限，API 与本地部署的模型一致，不随内存档位限制为 2/4/8 路。实际可用并发取决于供应商或本地推理服务的配置与容量。需要主动限制时，在部署环境文件中设置 `OCTOP_MODEL_CONCURRENCY=100` 等正整数；`0` 或不设置表示不限制。该值由 init 保存至数据库，按上面的维护流程停止旧 worker、记录停止证明并重新初始化后生效。它仅限制同时进行的请求数量，不代替上游的每分钟请求数或 token 速率限制，也不放宽账号 token 配额。

服务器任务仍按上述档位排队，每用户最多 8 个排队/审批等待任务；客户端执行工具的任务不占服务器工具任务槽。桌面模型请求只有在明确启用模型并发上限时才使用等待队列，等待最多 90 秒，待处理上限沿用全局/每用户队列配置。正在调用上游的请求不计入待处理队列。Web 转发连接池不设活动连接数上限，仅保留最多 16 条空闲连接；模型长连接不会被固定的 64 条转发连接额度阻挡。已运行的模型请求进行状态校验和用量结算时等待短事务处理，不因数据库队列瞬间满额而丢失回执。

每个角色另有一条 LISTEN 连接；初始化另用迁移锁和检查点连接。已加载 Agent 的记忆/检查点有自己的连接池，也需要计入 PostgreSQL 的 80 连接上限，并为备份和维护预留余量。队列满显式拒绝；未知模型请求保留未结算额度，启用模型限制时也保留对应槽位。日志写容器标准输出，由 Docker 限制轮转大小。

角色容器分别有内存和 PID 限制。整机仍需计入操作系统、worker 内已加载的专家、数据库缓存、媒体及构建占用。尚未验证 50 / 100 / 200 人目标，也未验证 20 分钟、2 小时或 24 小时稳定性。不能仅调大槽数或复制容器就承诺人数。

## 无容器工作区与空闲运行时回收

服务端不再创建个人 Docker 容器（`octop_private_*`）或 `octop_workspace_*` 命名卷，也不再预留 `OCTOP_SANDBOX_MEMORY` / `OCTOP_SANDBOX_TOTAL_MEMORY`。源专家定义、工作区文件与技能包通过 PostgreSQL `agent_workspace_files` 与 `company-runtime-skills` 只读内容寻址存储直接读取和发布。初始化只接受空库或同一安装的同版库。

员工个人专家的资料与模型授权可由 Worker 提供，个人对话及专家自动任务在指定员工客户端执行。调度端只记录到点任务和设备回执。客户端连接到其他 Worker 或重新登录后，仍按原员工、安装和项目核对。内置群专家由管理员按群启用，在服务端执行。

## 任务补读与故障核对

- 内置群专家按持久任务编号核对事件与回执。个人专家自动任务在指定客户端恢复连接后领取最近一次有效触发，等待窗口为 24 小时。
- 当前用户可访问 `GET /api/executions/{id}`、`GET /api/executions/{id}/events?after=0&limit=100`，以及 `POST /api/executions/{id}/cancel`，请求体为 `{"request_id":"唯一取消编号"}`。取消返回成功表示接受命令，不表示外部写入已回滚。
- 原有 steer 继续使用运行时内的队列；运行时故障时不自动重放尚未执行的 steer。它不属于本版持久命令接口。
- 租约超时或进程异常后，任务进入 `unknown`，会话及未结算额度保留。设备迟到回执按操作号和连接代次核对；不把超时当作工具失败并自动重做。

维护命令使用运行环境中的 PostgreSQL 和私有配置。以下 `RUN_ID`、`INCARNATION` 必须来自实际查询结果，不能自行填写“已停止”。

```sh
octop execution nodes
octop execution list --state unknown --limit 100
octop execution inspect RUN_ID
octop execution drain --node runtime-worker --incarnation INCARNATION
```

在容器部署中，通过 `docker compose ... exec -T worker octop execution ...` 调用上述命令。worker 停止后，改用 `docker compose ... run --rm --no-deps worker octop execution ...` 创建短暂维护进程；它不启动运行时。其他嵌入式/离线管理 CLI 会拒绝修改已切换的执行域，配置管理继续使用在线管理入口。

恢复步骤：

1. 关闭入口，运行 `octop execution drain` 停止新领取，等待可确认的活动任务结束，再停止 worker 容器（优雅退出会自动释放数据库租约；强制终止需等待租约过期）。
2. 运行 `octop execution confirm-stop --node runtime-worker --incarnation INCARNATION`，传入该进程的完整启动代次。当前进程代次仅在租约释放或到期后接受确认。若租约仍处于活动期，命令会拒绝核验以防止误操作仍在运行的节点。
4. 核对未知任务的实际外部结果。证据 JSON 必须包含至少 10 个字符的 `reason`，以及 inspect 列出的每个未知模型请求的实际 token 数和每个未完成工具操作的回执。示例：`{"reason":"已与提供商账单及文件结果核对", "models":{"模型请求编号":123}, "tools":{"操作编号":{"status":"completed","sha256":"实际文件摘要"}}}`。没有相应项目时填空对象，不能随意填 0 或虚构回执。
5. 用私有证据文件运行 `octop execution reconcile RUN_ID --outcome completed --evidence /path/evidence.json`；也可使用 `failed` / `cancelled`。此操作记录审计证据、结算额度和解除会话，不执行工具。证据可在新的 worker 启动后核对，旧代次的停止记录会保留。
6. 更新 `OCTOP_WORKER_BOOT`，重建 worker 后启动 web/代理。设备重新连接后获得新代次；需要重新加载运行时和连接。旧代次无法继续写回。

不要对 worker 使用自动重启策略或直接 `docker restart`；旧执行域未确认停止时，新启动会失败。停止证明和业务结果核对是两个独立步骤。

## 扩缩容

在维护窗口中关闭入口，按恢复步骤逐一排空并停止**所有**旧 worker，记录每个节点、完整代次的停止证明。例如 8g 扩到 16g 时，先对 `runtime-worker` 与 `runtime-worker2` 完成核验，再将全部 Compose 命令切换为 `profiles/16g.env`，更新 `OCTOP_WORKER_BOOT` 并执行 `up -d --wait`。未单独配置时，worker2/worker3 也使用该启动随机值；若配置了 `OCTOP_WORKER2_BOOT`、`OCTOP_WORKER3_BOOT`，必须分别更新。缩容后移除已经核验停止且不在新档位中的旧服务容器。

init 在确认全部旧执行者停止后更新 `OCTOP_WORKER_URLS` 拓扑并重新分配用户。已有 PostgreSQL 工作区继续使用，旧任务及 unknown 占用保留，任何不确定模型/工具调用都不会自动重放。此流程支持同一 Docker 主机上的停机扩缩容，不提供在线用户迁移或跨主机卷复制。用户角色在管理员与员工之间变化可能改变分片，也应在维护窗口按同一停止核验流程切换。

## 分角色备份与回退

使用同一版本的备份脚本：

```sh
sudo python3 docker/enterprise/backup.py --roles --profile 4g --env /etc/octop.env --output /srv/backups/octop-roles-SNAPSHOT
```

脚本核对两库与数据目录的安装标识，停止写入组件，再根据数据库时钟等待最后一次 Worker 租约到期，通常最多约 30 秒。随后逐一核实原 Worker 的完整启动代次。若仍有续租或代次已变，脚本中止备份。确认停机后才备份两库、应用与媒体目录、密钥、目录标识及部署环境文件。核对 `manifest.json` 的 `complete=true` 和各文件的 SHA-256。

**分角色备份结束或失败后都保留写入组件停止状态**，需手动重建 worker。按上节核对并重建后再开放入口。备份包含环境文件及选定档位文件，须按私有数据保管。新主机按[整套恢复步骤](README.md#完整备份与恢复)还原同版两库、目录和密钥；恢复后沿用已保存的停止证明，创建新启动代次，不能让旧实例和恢复实例同时写同一安装身份。

回查 1.0.x 时使用保留的旧版实例或其匹配备份。1.1.0 运行期间新产生的资料需另行保留。

## 验收记录

部署验收应检查真实 Go/数据库与员工客户端联调、两个 Web 接入间重连补读、Worker/沙箱停止核验、模型/工具未知结果、重复请求、撤权与调岗、慢工具及通知/数据库中断。按实际负载记录硬件、构建摘要、到达率、接受/拒绝率、排队与完成率、HTTP 延迟、事件循环延迟、整机内存峰值、数据库连接、OOM 和恢复结果。进程与执行归属见[企业多进程架构](../../docs/developer/multi-process.md)。

## 群专家启用

群专家首版仅用于分角色 PostgreSQL 部署。从空库部署时，使用当前构建的 init 建立 Python schema 37，用同版通信服务初始化 Go schema 21。启动全部固定拓扑 Worker 后，由主 Worker 初始化来源、授权和群范围镜像。仅在全部执行节点就绪且声明群专家协议 2 时，企业管理员才能从公司架构的群管理中打开群专家开关；每群默认关闭。单体部署保持关闭。

先在部门群和项目群配置群可用专家并邀请，每群最多 3 位。`AUTO` 专家须已配置有效的企业全局模型，调用人仍须获准使用专家及该模型。暂停时先关闭群开关，保持新服务运行以完成取消、结果回执及用量补偿。回退前必须核清群任务、unknown 占用、模型预留和未确认待办；旧 Worker 的 schema 检查不接受当前数据库，不能绕过检查接管队列。启用、邀请和故障排查见[群聊专家指南](../../docs/user/group-experts.md)。

试点验收包括打开群开关、邀请专家、用 `@` 发出带引用和同事提及的问题、核对专家署名和群成员可见范围。用另一个设备清空该群历史后，确认旧提问已不可见且普通新消息继续同步。实际提供的搜索、生图和视频生成需用部署选定的服务分别跑通，视频按部署网络检查附件上传及下载。

群专家的调用核对与超时处理依赖 Go 迁移 0021，Python schema 为 37。未知群调用的审计与预估用量继续保留，其全局准入临时占位最多 30 秒，发起人的新群调用最多暂停 30 秒，已经受理的调用继续排队等待。Python、Go 和 PostgreSQL 所在主机须同步时钟；能力心跳独立续期，仍不能用过期凭据启用功能。
