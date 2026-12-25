# DWS 观测台 1.2.1 · SSH 无代理版

> 本项目使用 **GPT 6.3** 开发。欢迎通过微信 `sxt26297884` 交流。

## 1.2.1 修复 SSH 主机密钥无法保存的问题

如果管理机的 `ssh -G 主机名` 显示 `userknownhostsfile /dev/null`，普通 SSH 可能允许连接，但不会留下可供下次严格校验的主机记录。可指定监控专用文件，原 SSH 配置保持不变。以下过程使用现场已配置免密的系统账号。只在采集端部署，无需在数据库主机上安装新程序。

### 从 1.2 试运行

先将新包放到旧目录的上一级，在该位置用同一采集账号操作。示例假设原配置与主机清单在旧程序目录。使用外置路径时可复制配置后保留已核对的绝对清单路径。不要将数据库凭据、清单、指纹文件或真实采集结果提交到公共仓库。

```bash
umask 077
tar -xzf dws-monitor-1.2.1.tar.gz
cd dws-monitor-1.2.1
sha256sum -c SHA256SUMS
cp -n ../dws-monitor-1.2/config.json ./config.json
cp -n ../dws-monitor-1.2/hosts.json ./hosts.json
vi config.json
```

在现有 JSON 对象中增加以下字段，注意与相邻字段用逗号分隔。

```json
"ssh_known_hosts_file": "~/.ssh/dws_known_hosts"
```

留空时沿用 1.2 的 SSH 用户主机密钥路径。指定后，路径支持 ~/ 或绝对路径，必须是普通文件，不能含空格、通配符或指向 /dev/null。不要指定口令、私钥或其他业务文件。生产可由运维人员事先分发经过核验的 known_hosts 格式文件，这种方式直接运行 check-hosts，无需 init-ssh。

若清单含 localhost 且另有 local_host，先通过实例名、PID、主机名和部署清单确认 localhost 代表采集机本身。仅在确认后将 `"merge_localhost": true` 合入配置，同时确保 local_host 等于清单内本机的真实 IP 或别名。只合并字面键 localhost，合并主机的实例和磁盘目录，校验 PID 文件冲突。加载时不改写旧清单，discover 的新输出使用合并结果。expected_hosts 按合并后的条目数核对。若 localhost 指向另一台节点，应改为那台机器的实际地址，不要启用合并。

### 首次登记与复核

```bash
# 仅首次手工执行。需终端，按清单顺序跳过 local_host 并逐台运行 hostname。
python3 monitor.py init-ssh --config config.json
# 严格校验，检查所有实例和磁盘
python3 monitor.py check-hosts --config config.json
# 确认预检通过后测试实库
python3 monitor.py check --config config.json
```

首次出现 SHA256 指纹时，用已认证的控制台或运维台账核对**对应算法**的主机公钥指纹。以 ECDSA 为例，在目标机可信控制台运行 `ssh-keygen -lf /etc/ssh/ssh_host_ecdsa_key.pub`。匹配后才输入 yes。若不同或提示密钥已更换，立即停止并核实变更，禁止盲目替换。该命令不自动确认、不自动删除旧记录。任何一台失败即停止，已确认的条目保留，处理后可重跑。已有有效的系统级信任记录时，SSH 可能无需询问。

init-ssh 只运行 hostname，不查数据库。预检和常驻采集保持严格非交互模式。专用文件模式不复用已有 SSH 控制连接。服务与预检须使用同一账号、配置文件及密钥路径。试运行成功后再停旧服务、备份原数据并切换启动路径，使用原 --data 参数可延续历史。回退时停止新版、恢复旧启动路径和旧配置，保留专用文件也不会改变默认 SSH 配置。不要并行写入同一数据目录。

## 使用说明

面向 GaussDB(DWS) 8.1.3 的 Linux 只读采集工具。主程序用 Python 3.8+ 标准库，建议选用内网仍在维护的 Python 版本。无需 pip、Node、外网、CDN、外部数据库或常驻 Web 框架。实库需现场配套的 gsql 和动态库。主机采集使用已有免密 SSH 和远端 Python 3。所有项目文件只放在一台监控机上。包内不带 Python、数据库客户端、密钥或真实数据。

**建议先在测试库运行 `check`。** 全部 10 个页面均可离线演示。默认只监听 127.0.0.1，Web 只读本地快照。采样器仅在自有连接设置会话参数并在只读事务中查询固定视图，连接关闭时回滚。没有业务会话终止、取消、授权、执行任意 SQL 或修改数据库参数的入口。超时仅针对本工具的查询及本地客户端。SQLite、日志和报告会写在监控机。

## 集群内单机部署

从一台能免密登录其他节点的主机启动。管理端连接一个 CN 查询数据库视图，按主机合并需要读取的 CN、DN 线程，经过 SSH 标准输入发送本轮采集代码，收回结果后结束会话。历史、报告和 Web 服务都在这台管理机上。其他节点无需安装本项目或配置定时任务。

以下命令适用于在个人可写目录首次试跑。以已具备免密权限的系统用户执行，先确认 gsql 能以数据库只读账号非交互登录。生产路径与 systemd 部署见第 2、4 节。

```bash
umask 077
tar -xzf dws-monitor-1.2.1.tar.gz
cd dws-monitor-1.2.1
sha256sum -c SHA256SUMS
cp -n config.example.json config.json
# 填写 host、port、database、user、gsql 及认证配置
vi config.json
python3 monitor.py discover --config config.json --output hosts.json
less hosts.json
```

核实主机名、实例名、主备位置和数据目录。若当前为 23 台，可设置 `"expected_hosts": 23` 防止漏配。若程序运行在其中一台，如清单中的 dws01，可设 `"local_host": "dws01"`。这台机器通过本机子进程采集，另外 22 台分别使用 SSH。该名称必须与清单键完全一致，程序不根据 DNS 猜测本机。独立管理机保留空值。主机清单有误时先修正再预检。

```bash
python3 monitor.py check-hosts --config config.json
# 上一步异常数为 0 后，检查实库。确认视图和线程采集结果后启动。
python3 monitor.py check --config config.json
python3 monitor.py serve --config config.json
```

启动后在另一终端读取 `cat var/live/web.password`，按第 1 节的 SSH 隧道方式访问。打开“主机与磁盘”核对正常台数，点击主机行查看实例 PID。至少观察两轮，确认 I/O 定位中的匹配线程数与业务负载相符。

**升级与回退**　请保留旧程序、配置和数据目录，在新目录试运行。1.1 已有集中清单可沿用。如旧配置显式指定空 hosts_file，将其改为已核对的清单路径，否则仍会仅采数据库和已配置的管理机路径。1.0 的非空 probes 字段须从配置副本移除并重新生成清单。旧的远程脚本无需运行，程序不会调用或删除它们。仅允许执行旧版固定脚本的密钥需要改用已有远程执行权限的账号。确认测试通过后先停旧服务，备份数据，再切换服务路径，可复用原 --data。不要让两个服务同时写同一目录。回退时恢复旧程序、服务文件和配置。

## 1　五分钟离线试用

将压缩包传至 Linux 可写目录。解包后检查文件，再执行模拟演示。以下命令按 Bash 编写。

```bash
tar -xzf dws-monitor-1.2.1.tar.gz
cd dws-monitor-1.2.1
sha256sum -c SHA256SUMS
python3 -c 'import sys, sqlite3, zlib; assert sys.version_info >= (3,8); print(sys.version, sqlite3.sqlite_version)'
python3 -m unittest discover -s tests -v
python3 monitor.py serve --demo
```

在另一个终端以启动用户读取 `cat var/demo/web.password`。浏览器打开 [本机看板](http://127.0.0.1:8787)，用户名 `monitor`，密码为文件内容。若用远程运维终端，从工作站执行以下命令并保持隧道开启，再打开 [转发地址](http://127.0.0.1:18787)。

```bash
ssh -N -L 127.0.0.1:18787:127.0.0.1:8787 ops@monitor-host
```

模拟模式每 5 秒一次，首次启动预置 90 个历史点和一份模拟报告。点击概览曲线或历史时间回放当时的全部指标，选择“返回实时”退出。点击表格行可查看详情。暂停刷新只影响浏览器。按 Ctrl+C 停止。实库和模拟使用不同子目录、不同 Web 口令。不要将演示目录混入生产。

## 2　生产部署

### 2.1 安装和账号

建议部署在独立运维机，使用专有非 root 系统用户。提前准备好通过本行审批的 CN 地址、端口、目标库名、只读账号、配套客户端、证书和动态库。以下示例假设已建好 dwsmon 用户及同名组，家目录可用于 SSH 配置。使用管理员在压缩包所在目录首次安装。

```bash
install -d -m 0755 /opt
tar -xzf dws-monitor-1.2.1.tar.gz -C /opt
cd /opt/dws-monitor-1.2.1
sha256sum -c SHA256SUMS
install -d -o root -g dwsmon -m 0750 /etc/dws-monitor
install -d -o dwsmon -g dwsmon -m 0700 /var/lib/dws-monitor
install -o root -g dwsmon -m 0640 config.example.json /etc/dws-monitor/config.json
```

修改 `/etc/dws-monitor/config.json`。本节生产示例将 `hosts_file` 设为 `/var/lib/dws-monitor/hosts.json`，以便采集账号在数据目录生成清单。建议将 gsql 设为绝对路径。进程需要可读客户端依赖库，使用 systemd 时可在 `/etc/dws-monitor/client.env` 中配置现场实际的 `LD_LIBRARY_PATH=/opt/dws-client/lib` 等环境变量。systemd 环境文件不展开 shell 变量。保持客户端证书校验及行内加密传输要求。

数据库用户只需目标库连接权、相应系统视图的访问权和工作负载可见性。普通账号可能仅看到自己的 SQL。请 DBA 按现场补丁逐个评估统计读取权限，例如核对是否有适用的 gs_role_read_all_stats 角色及其授权范围，避免直接授予管理员权限。工具不创建用户、不执行 GRANT。数据库侧可另外为专用账号设置默认只读。建议由另一业务账号运行一条已批准的长查询，交叉检查能否看到用户、Query ID 和 SQL。

### 2.2 凭证

默认 `password_file` 留空，使用现场已验证可非交互登录的 gsql 环境或经批准的客户端启动器。也可指定绝对路径指向由 dwsmon 持有的单行口令文件，程序通过标准输入传入，参数列表中没有密码。该方式要求客户端能在无控制终端时从标准输入读取密码，必须在目标版本验证。若不支持，请使用行内认证启动器并将其路径配置为 gsql，启动器须透传全部参数、标准输出与退出码。不要在代码、JSON、命令行参数或工单中填写真实密码。

用管理员在安全终端创建文件的示例，口令由终端隐藏输入。口令文件属于明文凭证，仅在行内允许时使用。

```bash
install -o dwsmon -g dwsmon -m 0600 /dev/null /etc/dws-monitor/db.pass
read -r -s -p 'DB password: ' DWS_PASS
printf '%s\n' "$DWS_PASS" > /etc/dws-monitor/db.pass
unset DWS_PASS
```

### 2.3 预检和启动

以 dwsmon 用户使用与服务一致的动态库和认证环境执行。预检首先用 `current_setting('transaction_read_only')` 核验只读状态和分隔符，然后按配置访问视图及 SSH 主机。先按第 4 节生成清单并执行 check-hosts。若开启倾斜扫描，预检也会触发。预检会初始化本地数据目录及空 SQLite 表，正常情况下不写样本。

```bash
cd /opt/dws-monitor-1.2.1
CFG=/etc/dws-monitor/config.json
DATA=/var/lib/dws-monitor
python3 monitor.py check --config "$CFG" --data "$DATA"
python3 monitor.py once --config "$CFG" --data "$DATA"
python3 monitor.py serve --config "$CFG" --data "$DATA"
```

退出码 0 表示本次未记录采集错误，1 表示有部分异常，2 表示参数、启动或只读预检失败。0 仍需核对视图行数、权限及指标合理性。首次差分需要持续运行的 `serve` 取得两次有效采样。分两次启动 `once` 不共享内存基线。查看 `/var/lib/dws-monitor/live/web.password`。浏览器使用 1 节的 SSH 隧道，HTTP Basic 仅适合受保护的本机或加密隧道。需要多人共享时，由行内网关提供 TLS、身份认证、审计与限流。只读服务未实现多用户授权和操作审计。更换 Web 口令时停服，用 16 位以上随机 ASCII 字符更新此文件，权限 600，再启动。

确认前台试运行结束，管理员安装服务。确认 `/usr/bin/python3` 符合版本要求，否则先修改服务文件。若使用 --hosts 前台测试，安装服务前请将 hosts_file 写入实际配置，服务不继承前台参数。

```bash
install -m 0644 deploy/dws-monitor.service /etc/systemd/system/dws-monitor.service
systemctl daemon-reload
systemctl enable --now dws-monitor
systemctl status dws-monitor --no-pager
journalctl -u dws-monitor -n 60 --no-pager
```

同一份数据目录只运行一个常驻采集器。改配置后 `systemctl restart dws-monitor`。停止并禁用用 `systemctl disable --now dws-monitor`。回退版本先停服，保留整个数据目录和既有配置备份，再切换程序。工具不对 DWS 建表，停服无需清理数据库对象。

## 3　配置与采集成本

| 参数 | 出厂值 | 说明 |
|---|---|---|
| host / port / database / user | 示例值 | 连接一个 CN，PGXC 视图查询全局可见信息。倾斜针对所连库 |
| gsql / password_file | gsql / 空 | 客户端路径与可选的本地凭证路径 |
| web_port | 8787 | 可用 --port 临时覆盖 |
| interval / timeout | 30 / 8 秒 | 采样开始间隔与单条 SQL 超时，客户端额外预留 3 秒。按顺序执行，不重叠，超时会延后下轮 |
| limit | 1000 | 各视图行数上限，线程为该值的 10 倍，多取一行识别截断 |
| long_seconds / disk_pct | 300 / 85 | 达到阈值即标记 |
| skew_interval | 0 | 关闭全库倾斜扫描。设 86400 可启动即查，此后每 24 小时查一次，最短 3600 秒 |
| min_table_mb / skew_ratio | 1024 / 1.0 | 表大小下限 MiB 与倾斜率阈值。1.0 代表 100% |
| keep_days / report_time | 7 / 08:00 | 历史及报告保留天数、监控主机本地时间 |
| disk_paths | [] | 管理机额外磁盘路径。默认使用主机清单内的 disk_paths，避免重复 |
| hosts_file | hosts.json | 相对主配置所在目录解析。默认清单缺失会提示生成并退出。显式留空且无 --hosts 时关闭主机清单采集 |
| local_host | 空 | 选填一个清单键，本机直接执行采集，其他主机用 SSH。留空时全走 SSH |
| expected_hosts | 0 | 0 关闭数量校验。设为实际主机数后，发现和加载时检查数量，不符则退出。只检查清单条目数，仍须核对物理主机 |
| ssh_known_hosts_file | 空 | 监控专用 SSH 主机密钥文件，空值沿用用户配置 |
| merge_localhost | false | 仅在确认 localhost 与 local_host 同机后开启 |
| ssh_workers | 6 | 并行主机数，范围 1～24 |
| ssh_timeout | 10 秒 | 单台每轮总超时，范围 3～120 秒，SSH 建连超时 4 秒 |
| sql_text | masked | 默认屏蔽常见字符串、数字和注释，复杂语句可能整体隐藏。hidden 隐藏 SQL 正文，raw 保留库返回的前 2048 字符 |

每轮通常建立 4 个依次执行的 gsql 短连接，首次或预检会增加查询。`LIMIT` 无法保证降低视图内部跨节点汇总或排序开销。大集群建议先用 30～60 秒周期和少量主机观察负载。倾斜视图可能扫描大量元数据，表数上万的库先在测试环境评估。大表过滤并不保证视图内部只扫描大表。扫描失败时保留上次结果和时间并展示异常。

本地 SQLite 使用 WAL，快照压缩，活跃 SQL 另建检索表。每天活跃明细行数约为 86400 ÷ 周期秒数 × 平均活跃数。30 秒、平均 100 条时每天约 28.8 万行。至少观察一天后按实际文件增长预留容量。每小时清理超期记录，SQLite 可复用空间，物理文件可能不会立即缩小。历史 SQL 与报告均应视同敏感运维数据，目录权限 700，建议使用受控加密卷。脱敏为启发式规则，仍可能包含标识符、用户名等，严格环境建议先设 hidden。修改策略不会清理旧记录。

## 4　SSH 无代理采集

### 4.1　部署位置和要求

只在一台可登录各主机的运维机或已获批准的集群节点上运行主程序。每轮每个 SSH 地址建立一次会话，同时处理该机所有 CN/DN。23 台主机配置 23 个地址即可。一台 4 DN + 1 CN 只用一个地址。若管理机也是数据库主机，清单也要包含它。指定 local_host 后，本机与远端使用同一采集逻辑和超时时间。本机仍需要进程及文件读取权限。

- 远端只需已有 SSH 服务和 PATH 中可用的 python3，建议 Python 3.8+。固定调用 `python3 -I -B -S -`，从标准输入运行代码，关闭 Python 字节码缓存。无须 scp、远端脚本、单独的远端配置、定时任务、常驻服务或新端口。系统原有 SSH 审计日志仍会正常产生。
- 程序只下发当前主机的 PID 文件路径、磁盘路径、实例名和需要读取的轻量线程号，不传数据库密码、SQL 正文或其他机器清单。返回内容包含主机名、实例 PID、线程计数器和磁盘用量。
- **免密按操作系统用户生效。** 必须从监控机以实际服务身份测试。若现有免密只属于特定账号，模板中的 dwsmon 不会自动继承。按现场授权配置服务身份及目录权限，或给监控账号配置合规 SSH 访问。不要复制他人的私钥。需要不同用户名、端口或跳板时，在运行账号的 ~/.ssh/config 中定义 Host 别名，清单键使用该别名。
- 默认启用 BatchMode 与严格主机密钥校验。预先核验 known_hosts，确认允许执行非交互命令且远端登录脚本不向标准输出写欢迎词。不向工具传 SSH 密码。
- 远端用户需能读取对应实例的 postmaster.pid、/proc/<进程号>/task/<lwtid>/stat、io 和磁盘路径。若 hidepid 或系统权限策略阻止读取，请按权限流程处理。无法开放时可只采磁盘或只采数据库视图。

### 4.2　由 CN 一次生成主机清单

先按第 2 节填写数据库参数。以下命令在监控机以采集用户执行。示例将清单写到该用户可写的数据目录，不需要给服务用户 /etc 下的写权限。

```bash
cd /opt/dws-monitor-1.2.1
CFG=/etc/dws-monitor/config.json
DATA=/var/lib/dws-monitor
LIST="$DATA/hosts.json"
python3 monitor.py discover --config "$CFG" --output "$LIST"
```

discover 只查询 `pg_catalog.pgxc_node_env` 的 node_name、host 和 datapath，按主机分组生成清单。此步骤不会发起 SSH。省略 --output 可将 JSON 输出到终端。已有文件不会被覆盖，更新拓扑可先生成 hosts.new.json 并核对差异。清单中无须记录进程号，每次根据 PID 文件重新读取。生成的路径以数据目录下的 postmaster.pid 为约定，需与实际安装核对。

核对主机数、实例名、主备位置、目录和 SSH 名称，尤其检查视图是否仅返回当前在线或主用实例。视图权限不足时，可复制 deploy/hosts.example.json 到清单位置，按实际情况增减。主机必须使用唯一 SSH 别名、主机名或 IPv4 字符串，禁止填写 user@host、端口参数或命令。每个实例名仅分配给一台主机。主备切换、扩容或目录变更后重新生成并审核清单，重启服务加载。清单中的 disk_paths 由数据目录生成，可以改成实际挂载点，避免同一文件系统被重复列出。若只采磁盘，设置 instances 为 {} 并保留相应路径。

```json
{
  "dws01": {
    "instances": {
      "cn_5001": "/data1/cn/postmaster.pid",
      "dn_6001": "/data1/dn/postmaster.pid",
      "dn_6003": "/data2/dn/postmaster.pid",
      "dn_6005": "/data3/dn/postmaster.pid",
      "dn_6007": "/data4/dn/postmaster.pid"
    },
    "disk_paths": ["/data1", "/data2", "/data3", "/data4"]
  }
}
```

### 4.3　预检与运行

```bash
# 只测 SSH、Python、PID、主线程 io 可读性与磁盘，不需要数据库连接
python3 monitor.py check-hosts --config "$CFG" --hosts "$LIST"

# 测试只读事务、数据库视图与主机采集
python3 monitor.py check --config "$CFG" --hosts "$LIST" --data "$DATA"

# 在前台运行，至少等待两轮有效采样
python3 monitor.py serve --config "$CFG" --hosts "$LIST" --data "$DATA"
```

check-hosts 每台返回一行 JSON。alias 为清单键，transport 为本机或 SSH，host 为采集返回的实际主机名，instances 为可读实例数，pids 为各实例进程号，disks 为可读路径数。只传 --hosts 时使用默认参数，所有主机都走 SSH。此时 tasks 为 0 属于预期，预检不读取业务 SQL 线程。部分异常返回 1。check 中如有 WLM 无数据等提示，结合业务状态单独诊断。

**使用 systemd 时** 在 /etc/dws-monitor/config.json 中把 hosts_file 设为 `/var/lib/dws-monitor/hosts.json`。如直接编辑文件，以下为需要合并的配置片段，保留其他数据库和 Web 字段。

```json
{
  "hosts_file": "/var/lib/dws-monitor/hosts.json",
  "interval": 30,
  "ssh_workers": 6,
  "ssh_timeout": 10
}
```

前台 --hosts 优先于配置。模拟和手动报告模式不连接 SSH。程序只向清单列出的机器发起采集，不根据未经核对的数据库返回结果自动扩大 SSH 范围。

在 Web 的“主机与磁盘”查看每台主机身份、采集方式、可读实例数、线程数与异常，“I/O 定位”查看实际读取与可匹配线程数。每日巡检列出末次主机状态。超时或单台异常只影响该台，下轮重新尝试。失败后差分基线重建，需要再次连续采样。23 台按 6 路并发需要最多 4 批，若全部耗尽 10 秒超时，单轮可能用去约 40 秒外加数据库时间。调度不叠加，采样周期会延后。

## 5　定位口径

| 页面 | 数据源与解释 |
|---|---|
| 运行概览、活跃、长 SQL | PGXC_STAT_ACTIVITY 中 state 为 active，按 query_start 计算秒数。waiting 还可能是等待节点，不能直接当作锁 |
| 锁等待链 | 优先 PGXC_LOCKWAIT_DETAIL，8.1.3.200 起支持。不可用时回退 PGXC_LOCK_CONFLICTS，按节点、锁对象和模式冲突推断持有者。一小时后重试明细。显示多分支、疑似环路和未匹配项，最多 32 层、1000 条链。队列先后、跨节点事务和未支持的锁可能不完整。持有方最近 SQL 可能已执行结束 |
| CPU 定位 | PGXC_WLM_SESSION_STATISTICS 的 total_cpu_time 差分毫秒 ÷ 1000 ÷ 实际秒数，代表所有 DN 的平均占用核数。WLM 和 Linux 为两种观察来源，不要相加。首次、计数回退或无跟踪时不填差分 |
| I/O 定位 | PGXC_THREAD_WAIT_STATUS 中 wait io 汇总为等待线程数。8.1.3 不依赖未启用的峰值 IOPS。启用主机采集后按物理读写字节差分计算 MiB/s，未配置主机时仅显示等待，不能判断真实吞吐量 |
| 数据倾斜 | PGXC_GET_TABLE_SKEWNESS。skewratio = (最大 DN 空间 − 最小 DN 空间) ÷ 平均 DN 空间，按字节占用衡量，可超过 1 |
| 磁盘 | shutil.disk_usage 读取指定文件系统，使用率为 used / total，未接入的主机不在统计内。相同挂载点多个目录会分别列出 |
| 历史 SQL | 轮询活跃会话，保留快照，可按时间、用户、节点、PID、Query ID 和 SQL 片段回查。多条记录可能属于同一次运行。无法补采两次轮询之间结束的短语句，不能替代审计 |
| 巡检 | 最新到期时点之前 24 小时的样本汇总。常驻进程每约一分钟检查到期时间，停机后只尝试最近一期，有样本才出报告 |

**线程映射要点**　先匹配非零且唯一的 query_id 与库名，再按节点映射到主机，并用 lwtid 读取该实例任务目录。两次采样还要核对线程启动时钟、数据库 tid、CN、PID、Query ID 和语句开始时间。未唯一匹配的线程不分摊给任意 SQL。Linux CPU 是 utime 与 stime 的时间差，I/O 是 read_bytes 与 write_bytes 的差。页面显示成功读取线程数和可匹配线程数，差分还需连续观测。异步刷盘、缓存命中、后台写入、采样时差、线程切换和短任务都会造成偏差。不能用 CN 的 PID 代替 DN 的 lwtid。

## 6　运维和排错

- 缺少清单时检查 hosts_file 是否相对配置文件所在目录解析。独立运行 discover 只生成清单，首次运行不覆盖已有文件。核对后再启动采集。
- 免密失败时，使用与服务一致的操作系统账号执行 `ssh -T -oBatchMode=yes -oStrictHostKeyChecking=yes dws02 'python3 -I -B -S -V'`，将 dws02 替换为清单名称。检查登录环境、known_hosts 和解释器路径。免密与 /proc 读取权限需要分别验证。
- 异常提示清单未覆盖活跃节点时，核对节点名、在线主备及切换记录，重新生成清单副本比对。若主机异常，先核对网络、PID 文件、目录挂载和 /proc 读取权限。不要直接把无法读取的值当成零。

- 手工巡检可执行 `python3 monitor.py report --config /etc/dws-monitor/config.json --data /var/lib/dws-monitor`。只读取本地近 24 小时历史，输出 `live/manual-日期.html`，同日重跑替换手工报告。每日文件名为 `report-日期.html`。
- 连接失败先用相同系统用户核对 gsql 版本、库路径、认证、端口和证书。主查询失败暂停约 60 秒再试，识别到认证错误时暂停 900 秒。认证报错请先停服纠正凭证，避免触发账号锁定。工具不回显 gsql 原始错误文本。
- 预检遇到分隔符错误时确认 `gsql -X -q -A -t -z -0` 支持以 NUL 分隔字段和记录，客户端编码为 UTF-8，启动器不得向标准输出写提示。缺字段时先对照 `collector.py` 的 VIEWS 与现场补丁。连接正常而数据为空，核实跨用户权限、WLM 配置和任务是否持续足够长。
- 采集失败和超限会单独提示，快照过期时看板提示。历史检索超时请缩小时间范围。若历史写入失败，检查本地数据目录权限、空间、WAL 文件与是否存在第二个采集进程。没有自动扩容、清理业务表、终止会话或主动发送外部告警的功能。
- 监控机与浏览器请统一时区并同步时钟。报告按监控机时间，界面时间按浏览器时区展示。生产目录应与演示数据隔离，不同集群请分别指定数据目录和端口。

## 7　依据与交付

字段与补丁差异参考《数据仓库服务开发指南 8.1.3》文档版本 38 的 14.3.175、178、180、181、196、205、218 节。另可查阅[华为云 gsql 参数](https://support.huaweicloud.com/tg-dws/dws_gsql_006.html)与[8.1.x 锁等待排查说明](https://support.huaweicloud.com/intl/en-us/trouble-dws/dws_09_0054.html)。工具运行不访问这些网址。测试范围和未验证功能见 VALIDATION.md。
