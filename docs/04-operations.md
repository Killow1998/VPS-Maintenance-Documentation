# 备份、排障与隐私

[返回目录](../README.md)

XBoard 的用户、流量、配额和服务管理见[终端工具手册](08-terminal-tool.md)。CPA/Claude 的模型用量与账号管理见[部署指南](09-cpa-claude.md)和[工具包](../scripts/cpa/README.md)。

## 1. 每台机器的私有记录

在仓库之外建立访问受限目录，或使用密码管理器。以下只是字段列表，不要在公开文件中填写真实值：

```text
实例标识、机房、IP、OS、CPU/内存/磁盘规格
SSH 用户、端口、公钥指纹、救援入口
本地私钥所在路径，不复制私钥内容
XBoard 版本、镜像 digest、面板本地地址及随机后台路径
管理员账号和密码的私有存储位置
节点 code、ID、协议、SNI、内核版本
节点私钥、UUID、订阅 token 的私有存储位置
用户列表、额度、到期日和订阅链接
服务商计量口径、节点字节额度、重置日期及时区
服务器配置路径、备份时间和恢复方法
是否配置 Scholar、原出口和回滚规则、最近验收结果
```

不要把私有记录命名后放进公开仓库“等以后再忽略”。`.gitignore` 不会移除已经跟踪的内容。泄露后首先撤销 / 轮换凭据，再评估历史清理，仅删除当前文件不足以消除历史泄漏。

## 2. 在线备份

下例针对 SQLite 版本，数据库在 `/opt/Xboard/.docker/.data/database.sqlite`。先核对真实路径和数据库类型；MySQL 部署使用对应的一致性备份方法，不运行这个例子。

不要直接复制运行中的 SQLite 主文件作为唯一备份，最新提交可能仍在 WAL。使用在线 backup API：

```bash
umask 077
backup_dir="/var/backups/xboard/$(date -u +%Y%m%dT%H%M%SZ)"
install -d -m 0700 "$backup_dir"
python3 - "$backup_dir/database.sqlite" <<'PY'
import sqlite3
import sys

source = sqlite3.connect('file:/opt/Xboard/.docker/.data/database.sqlite?mode=ro', uri=True)
backup = sqlite3.connect(sys.argv[1])
try:
    source.backup(backup)
    result = backup.execute('PRAGMA quick_check').fetchall()
    if result != [('ok',)]:
        raise RuntimeError(result)
    print('SQLite backup verified')
finally:
    backup.close()
    source.close()
PY
```

只有看到成功结果才继续变更。另行备份 `.env`、Compose 配置、节点 YAML、原生 JSON、nginx 和相关 systemd 配置；需要恢复整套服务时，这些文件同样重要。备份敏感性等同生产数据库，限制权限，定期保留仓库外的安全副本。

路由变更另存目标节点原始字段，并优先局部回滚。整库恢复用于经过确认的灾难恢复，不是普通路由试错的回退按钮。

## 3. 快速定位故障

| 现象 | 先查什么 | 不应直接断言 |
| --- | --- | --- |
| 订阅更新失败 | 直连订阅端点、HTTP 状态、nginx、token、返回格式 | 一定是节点内核问题 |
| 更新后 `proxies: []` | 用户权限、额度、过滤参数、User-Agent、模板 | 随意增加格式参数一定有效 |
| 代理组循环报错 | 各组实际引用列表，组是否包含自身 | 重装客户端会修好错误 YAML |
| 所有用户同时 timeout | 同一时段端口、节点日志、OOM、出口、控制通道；透明反代还需查回包策略路由 | 一定是晚高峰或某一种内核有 bug |
| 只有一个设备出错 | 本机代理端口、覆盖配置、TUN、浏览器扩展、有效规则 | 一定要换服务器 |
| TUN 开启后失联 | 节点/订阅地址直连、路由回环、DNS bootstrap | 加更多 DoH 就一定不会泄漏 |
| TUN 开启后 Tailscale 断连 | Tailscale 控制域名解析、TUN 排除网段、目标路由 | 一定是服务器或 Tailscale 账号故障 |
| DIRECT 测速红色，代理正常 | 测速 URL 是否直连可达，再测普通国内站点 | 直连网络整体不可用 |
| 国内网站关闭代理可访问，开启后间歇超时 | 有效 DIRECT 规则、直连专用 DNS、海外 CDN 是否触发不可达 fallback、DNS 连接实际出口 | 一定是网站封禁 VPS，或逐站加规则才可解决 |
| 可以上网但面板不计量 | 节点控制 URL、认证、推送、报表任务、数据库计数 | 转发正常就等于面板所有功能正常 |
| Scholar 首页能开、搜索报错 | 实际搜索状态、结果内容、目的地出口 | 首页 200 等于 Scholar 已修复 |

排障先保留时间点、设备、网络和错误，再一次只改一个变量。拿同一请求的客户端和服务端证据对照，不同时更换 SNI、密钥、DNS、内核和机房。

国内网站的 DIRECT 规则与 DNS 选路需要一起验证，通用配置见[订阅 DNS 分流](02-xboard-deploy.md#通用-dns-分流)。测试旧/新配置时使用独立冷缓存和实际订阅内容，记录 HTTP 结果与命中路由。静态 AI 端点返回 200 只证明该网络请求成功，不能代替登录后的对话验收。共享模板上线后，客户端需刷新原订阅，且检查 DNS 覆写没有盖回旧值；回滚仅恢复相关模板并清缓存，不覆盖正在计量的整库。

常用只读检查：

```bash
systemctl is-active xboard-node
journalctl -u xboard-node --since '10 minutes ago' --no-pager
ss -lntup
free -h
df -h /
```

日志可能包含 IP、域名、用户标识或 token。公开提问时只提供脱敏后的相关错误，不整段上传 `.env`、订阅 YAML、数据库或连接日志。

### 3.1 透明反代：服务正常但外部全部 Timeout

**适用范围**：已有 nginx stream 入口使用 `proxy_bind $remote_addr transparent`，将外部连接转发给本机回环后端，并通过策略路由接回后端响应。本节不是新的 443 共用安装教程；节点直接监听公网 443、普通 HTTP 反代或非 networkd 管理的系统，不要照搬。

典型故障表现是 SSH 可达、443 能建立 TCP 连接、本机节点健康检查成功，但真实客户端仍超时。nginx 透明源地址绑定需要配套内核回包路由，监听正常不等于完整转发路径正常，参见 [nginx 官方 proxy_bind 说明](https://nginx.org/en/docs/stream/ngx_stream_proxy_module.html#proxy_bind)。

一次维护案例中，两条回包规则缺失，而专用表中的 local 路由仍存在；仅恢复原规则后，两个外部代理探测恢复。故障前发生过自动更新及网络服务重启，但没有历史规则删除审计，不能把具体删除进程说成已直接取证。未发现资源或配额耗尽，也不能据此将其他 Timeout 一律归入此原因。

先核对以下只读信息；`MAIN_INTERFACE` 是实际网卡名，表号 `1443` 仅对应下方示例，其他部署需替换：

```bash
systemd --version
systemctl is-active systemd-networkd
networkctl status MAIN_INTERFACE --no-pager
ip -4 rule show
ip -4 route show table 1443
systemctl show ROUTE_SETUP_UNIT -p ActiveState -p SubState -p ActiveEnterTimestamp
journalctl -u systemd-networkd --since '30 minutes ago' --no-pager
```

`ROUTE_SETUP_UNIT` 是该机器已有的路由初始化 unit。查看其定义以及 nginx 的依赖，并与 apt 历史、故障时间对照。若初始化是 `Type=oneshot`、`RemainAfterExit=yes`，其 active/exited 只说明以前执行过；内核规则后来丢失时，nginx 的 `Requires=` / `After=` 不会自动重新执行已完成的初始化。

systemd 255 的 `ManageForeignRoutingPolicyRules=yes` 是默认值，会清理未声明于 `.network` 配置的非 kernel 协议规则。因此仅用一次 `ip rule add` 加规则，再保证开机先运行，不足以覆盖运行期间的网络服务重启。版本与行为以目标机为准，参见 [systemd v255 官方 networkd.conf 文档源](https://github.com/systemd/systemd/blob/v255/man/networkd.conf.xml)。

### 3.2 将必要规则纳入网络管理器配置

先恢复访问，再单独验收持久化。恢复时优先使用该机器已审阅、可重复执行的路由恢复脚本，只补缺失项，不清空规则或路由表，不同时更换 DNS、SNI、密钥和内核。

对于上述 networkd 场景，先从 `networkctl status` 的 `Network File` 确定实际生效文件，例如 `/run/systemd/network/10-example.network`。在 `/etc/systemd/network/10-example.network.d/90-transparent-return.conf` 添加 drop-in；`10-example.network` 必须换成实际文件的同名 basename。不要直接修改 `/run` 下的生成文件，也不要用新的宽泛匹配配置接管所有接口。

下面是**示例拓扑**的完整规则段：后端源地址为 `127.0.0.1`，两个 TCP 源端口分别为 `1443` / `9443`，专用表号 `1443`、优先级 `1441` 已确认无冲突。部署时逐项核对，不把示例数字当作所有服务器的固定值：

```ini
[RoutingPolicyRule]
From=127.0.0.1/32
IPProtocol=tcp
SourcePort=1443
Table=1443
Priority=1441

[RoutingPolicyRule]
From=127.0.0.1/32
IPProtocol=tcp
SourcePort=9443
Table=1443
Priority=1441
```

drop-in 合并规则和字段含义见 [systemd v255 官方 systemd.network 文档源](https://github.com/systemd/systemd/blob/v255/man/systemd.network.xml)。这段仅声明 policy rules，不会自动创建表中的 `local 0.0.0.0/0 dev lo` 路由，也不负责防火墙。保留并独立验证已有的开机路由初始化和内部端口保护；若本机路由也会被网络管理器清理，需为其另行设计持久化，不能只验收两条规则。

不要为了局部规则丢失而直接全局关闭 foreign rule/route 清理或关闭自动安全更新。也不要随意改动 DHCP、公网地址、默认网关或原本未受管理的 loopback。此例仅验证 IPv4；不能据此新增 AAAA 记录或宣称 IPv6 已可用。

### 3.3 备份、失联回滚和真实验收

网络服务重启可能导致当前 SSH / 代理连接中断，必须先取得授权，并准备服务商控制台等独立救援入口。

1. 在仓库外、权限为 0700 的私有目录备份已有 drop-in、主网络文件、恢复脚本和规则/路由/接口地址快照；不存在的旧文件要明确记录为“不存在”。记录新配置哈希，不覆盖其他应用配置。
2. 准备并审阅本机回滚脚本：只恢复本次修改的文件，原来不存在则只移除本次新增文件；校验哈希，防止覆盖变更后他人又做的修改。随后有界等待 networkd reload，即使 reload 失败也应尝试已知可用的临时规则恢复。
3. 安装配置前启动独立于 SSH 会话的本机延时回滚任务，并确认 timer 正在等待。五分钟是示例窗口，部署前按预计验收时长设置；不得为了省事在测试前取消。回滚不能保证救回所有网络故障，控制台入口仍需保留。
4. 安装 drop-in 后运行 `networkctl reload`，检查日志是否有未知字段或配置错误；核对每条规则的源地址、协议、源端口、表号和优先级，确保没有重复或遗漏。
5. 在授权窗口执行一次真实 `systemctl restart systemd-networkd`，重新连入后检查规则、local 路由、网络服务及 SSH。对比公网地址和默认网关未变，不把只 reload 或语法通过当作 restart 验收。
6. 从外部设备明确使用目标节点访问两个独立的小型 HTTPS 测试端点；避免测试不知当前选中哪个节点的策略组。再检查 HTTPS 订阅入口。根路径返回预设 404 可证明相应 TLS/入口可达，但不是带 token 的订阅下载成功；真实订阅需在私有环境另测返回格式、节点和规则。
7. 所有验收通过后才停止本次 rollback timer，确认它没有执行，保留私有备份与手动回滚方法。若失败，按预案回滚并重新测外部请求；不要顺手修改用户配额或重置数据库。

下面仅展示延时回滚的命令形态，**不是现成回滚脚本**。先实现并审阅脚本，再将大写占位符替换为本次私有备份路径和唯一 unit 名；实际凭据与路径不回填到本仓库：

```bash
systemd-run --unit=ROUTE_ROLLBACK_UNIT --on-active=5m \
  /bin/sh /PRIVATE_BACKUP_DIR/rollback.sh /PRIVATE_BACKUP_DIR
systemctl list-timers --all ROUTE_ROLLBACK_UNIT.timer
# Only after external acceptance:
systemctl stop ROUTE_ROLLBACK_UNIT.timer
systemctl show ROUTE_ROLLBACK_UNIT.service -p ActiveState -p ExecMainStartTimestamp
```

**已验证的边界**：2026-10-14 维护案例在 Ubuntu 24.04 / systemd 255 上实际重启 networkd 后，两条规则仍在，外部两个节点探测成功；接口地址、默认网关不变，未重启节点或 nginx。该案例没有执行整机重启、全新 VPS 重装或长时间可靠性测试，不能将这些状态写为“已通过”。

### 3.4 TUN 与 Tailscale 共存

**执行位置：出现故障的客户端，不是 XBoard VPS。** 本节针对 Linux 上的 Clash Verge Rev / Mihomo，且客户端使用 `auto-route: true`、`auto-redirect: false` 与 Fake-IP 黑名单模式。其他系统、客户端、DNS 模式或启用了 `auto-redirect` 时，需要按实际路由和防火墙单独检查，不能直接宣称此方案适用。

一次故障中，TUN 开启期间 Tailscale 控制连接使用了 Fake-IP 并超时；关闭 TUN 后连接恢复。这表明 DNS 或路由冲突值得优先检查，但不证明所有 Tailscale 故障都由 Fake-IP 引起。先保留控制台、局域网 SSH 等独立入口：**如果当前 SSH 本身走 Tailscale，切换 TUN 可能使连接中断。** 不要为了测试而重启网络、重置 Tailscale 登录或覆盖整个订阅。

1. 在故障设备记录 TUN 开关、当前订阅、Tailscale 状态、DNS 和路由。下面将 `PEER_IP` 换成自己的 Tailscale 对端 IPv4 地址；不要把输出中的私有地址或设备名发到公开场所。

   ```bash
   read -r -p 'Tailscale 对端 IPv4: ' PEER_IP
   systemctl is-active tailscaled
   tailscale status
   getent ahostsv4 controlplane.tailscale.com
   ip -4 rule show
   ip -4 route get "$PEER_IP"
   tailscale ping --c=3 --timeout=5s "$PEER_IP"
   ```

   `PEER_IP` 只保存在当前终端会话中。如果控制域名解析到当前配置的 Fake-IP 地址池，需要继续检查 DNS；地址是否为 Fake-IP 要与本机 `fake-ip-range` 对照，不能只根据地址猜测。`tailscale ping` 与真实 SSH 连接应分别测试。

2. 备份当前订阅的本地扩展覆写。以下是需要**合并到现有配置**的字段示例，不是完整订阅，也不能直接覆盖已有 `tun`、`dns` 或 `rules` 列表。具体编辑入口参见 [Clash Verge Rev 脚本说明](https://github.com/clash-verge-rev/clash-verge-rev.github.io/blob/main/docs/guide/script.md)。若已有脚本 `main`，在现有逻辑中追加，不要替换整个函数。

   ```yaml
   tun:
     route-exclude-address:
       - 100.64.0.0/10
       - 'fd7a:115c:a1e0::/48'
   dns:
     fake-ip-filter:
       - '+.tailscale.com'
       - '+.tailscale.io'
       - '+.ts.net'
     nameserver-policy:
       '+.ts.net': system
   rules:
     - PROCESS-NAME,tailscaled,DIRECT
     - PROCESS-NAME,tailscaled.exe,DIRECT
     - DOMAIN-SUFFIX,tailscale.com,DIRECT
     - DOMAIN-SUFFIX,tailscale.io,DIRECT
     - DOMAIN-SUFFIX,ts.net,DIRECT
     - IP-CIDR,100.64.0.0/10,DIRECT,no-resolve
     - IP-CIDR6,fd7a:115c:a1e0::/48,DIRECT,no-resolve
   ```

   将网段和域名追加到原有列表；将直连规则放在会匹配这些流量的代理或兜底规则之前。先检查网段是否与其他 VPN、运营商 CGNAT 或已批准的子网路由冲突；使用 Tailscale 子网路由时，还需单独检查相应子网。[Mihomo 的 TUN 规则](https://wiki.metacubex.one/config/inbound/tun/)和 [Tailscale 的 VPN 共存说明](https://tailscale.com/docs/reference/faq/other-vpns)说明了这些限制。

   `fake-ip-filter` 上述写法仅适用于 `blacklist`；`whitelist` 和 `rule` 模式的含义不同，不要直接追加。共享订阅中的 `.ts.net: system` 使用设备的系统解析器，需确认系统能解析该设备的 MagicDNS 域名；不能仅凭订阅内容认为每个客户端都已生效。如果系统解析失败，可在已启用 MagicDNS 的单台设备上评估使用本机 Tailscale 的 [MagicDNS 解析器](https://tailscale.com/docs/reference/quad100) `100.100.100.100`，先确认地址可达且无 DNS 回环。不要在所有用户设备上无条件强制使用该地址：未运行 Tailscale 的设备无法依赖它。若已有同域名策略，先处理冲突。配置了 `direct-nameserver` 时，还需检查 `direct-nameserver-follow-policy`：启用它可能改变其他直连域名的解析，须先评估现有策略，不能无条件覆盖。

3. 验证合并后的客户端配置，重新应用现有订阅，再在有独立救援入口时打开 TUN。确认有效配置包含目标字段；检查对端路由走 `tailscale0`，控制域名不再返回 Fake-IP，持续测试 Tailscale ping、实际 SSH 和原有代理网站。订阅更新或其他覆写可能改变最终配置，须检查实际生效结果。
4. 若失联，使用独立入口关闭 TUN，恢复本次修改前的客户端覆写并重新应用；若他人期间改过配置，先比较差异，不覆盖后续修改。不要回滚服务器数据库、清空防火墙或重新登录 Tailscale。

使用 XBoard 集中分发时，`clash` 与 `clashmeta` 是不同客户端使用的模板，并非需要两个订阅链接。先备份并同步更新实际使用的模板，保留原有节点、规则和用户数据；客户端还需更新并重新应用订阅。客户端自身的 DNS/TUN 覆写可能优先于订阅，Android 等平台也可能限制多个 VPN 同时运行，因此仍需分别检查生效配置及连接。

**验收边界**：一次 Linux 客户端修复后，TUN 开启期间连续 5 分钟的 16 次采样均正常，控制域名未返回 Fake-IP，Tailscale 连接及控制服务请求可用。此结果不代表所有网络或其他操作系统已经验收，也不证明每次故障只有一个原因。

## 4. 计量与每月重置

日常查询与人工操作可使用[免安装 Python 终端](08-terminal-tool.md)：本地启动，复用 SSH 隧道和现有管理接口，提供用户用量、个人订阅链接、用户与配额管理；不替代下述部署时的月度任务。

先验证用户通过节点产生的一小段已知流量确实进入计数。长期为零时检查节点到 `http://127.0.0.1:7001` 的控制面连接，而不是先修改计费额度。

用户计数与节点总池是两个对象。每月重置方案应逐项记录：

- 用户重置由哪个 XBoard 任务执行，何日、何时区。
- 节点计数是否由当前版本自动重置。
- 若需额外 timer，它的目标 node code、下一次运行时间、漏跑补偿行为。
- 重置前的一致性备份、执行日志与事后计数核对。

人工核查不能触发一次真实重置。更换节点名或 code 后，复核相关任务的目标，禁止继续沿用其他部署的硬编码标识。额度换算始终区分 GB 与 GiB，并核对服务商是否存在账户共享额度、超额费用或不同重置周期。

## 5. 更新与切换

更新前记录 OS、XBoard commit / 镜像 digest、节点与内核版本，阅读升级说明并完成备份。面板升级、内核升级、出站切换是不同操作，不捆在一起做。

如果用户当前正通过待维护节点与助手通信，提前说明中断窗口，准备独立 SSH / 控制台访问和回滚方法。不要保证“PID 不变就不会断线”；内部配置重载也可能重建连接。

更换实例时先让新节点通过订阅、转发和计量测试，再迁移用户并验证，最后由用户明确确认销毁旧机。停止机器不等于停止服务商收费。

### 5.1 容器内 PHP 安全更新

2026-10-21 更新：PHP 官方针对 [CVE-2026-109618](https://github.com/php/php-src/security/advisories/GHSA-w8hw-w9fx-j79w) 和 [CVE-2026-109619](https://github.com/php/php-src/security/advisories/GHSA-6wmf-4rv5-p3rp) 发布修复。对应分支的修复版本为 8.2.35、8.3.36、8.4.27、8.5.12；实施时重新查阅[官方安全公告](https://www.php.net/)和[8.2.35 发布说明](https://www.php.net/releases/8_2_35.php)，不要将旧教程的版本号当作永远最新。

**执行位置**：生产 VPS 做备份、隔离验收和切换；编译放在另一台有 Docker、相同目标架构且资源充足的机器。1 GB VPS 不适合一边服务用户一边编译 PHP。限制构建的 CPU、内存、swap、并发任务和磁盘预算；不用全局 Docker prune 释放无关项目的数据。

1. **识别实际运行环境**。记录运行容器的 image ID/digest、PHP 版本、API/ABI、扩展、Swoole、架构、入口脚本、Compose 和持久卷。`latest` 既不会自动更新运行容器，也不保证拉取的新镜像已含修复。更新宿主机 PHP 包不能替换容器中的 `/usr/local/bin/php`。Octane/Swoole 处理 Web 请求时，不能因 SAPI 显示 CLI 就判断没有风险。
2. **先准备恢复材料**。完成 SQLite 在线备份及完整性校验，保存 `.env`、Compose、节点/入口配置、模板摘要和用户身份/配额摘要。按实际配置备份 Redis：它可能使用 Unix socket，而非 TCP 6379。保留旧镜像及其明确的恢复 tag/digest，并验证镜像归档 SHA-256；不能依赖随后可能指向其他版本的 `latest` 回退。
3. **优先兼容性最小的修复**。先验证官方或上游应用镜像是否真正包含修复；没有时才制作应用版本不变的 PHP 修复派生镜像。从官方固定 digest 获得源码并校验官方 SHA-256，保留编译选项，更新核心及随 PHP 捆绑的扩展。不能只拷一个 PHP 二进制而遗漏 opcache 等模块。第三方 Swoole/Redis 扩展需核对 API/ABI、加载和真实功能；跨 PHP 大/小版本时另作迁移，不照搬旧模块。
4. **在构建机验证后传输**。核对 PHP 版本、扩展集合、启动告警和 `composer check-platform-reqs --no-dev`；保留可重现的脚本、基础镜像/源码 digest 和构建日志。不要将生产数据库、`.env`、订阅或密钥发到构建机；还要确认镜像历史层没有包含这些信息。传回镜像归档时检查大小、SHA-256 和目标机架构，再加载。给生产 Compose 使用明确的修复镜像标识，避免无意拉取新应用版本。
5. **隔离验收，而非复制生产后台任务**。在 VPS 上使用数据库副本、独立 Redis/日志目录和仅 loopback 发布的临时端口；限制 CPU/内存，关闭候选容器的队列/定时任务，避免重复计量、重置或通知。比较应用代码/依赖摘要、数据库 schema，以及同一自测账号的真实订阅节点、DNS、策略组和规则。测试结束确认候选已停止，释放小 VPS 内存。测试副本与日志仍是敏感资料。
6. **只切换面板应用镜像**。核对规范化 Compose 除 image 外没有变化；保留原持久卷、端口绑定、用户与规则。提前审阅并启动独立的延时回滚任务，核对其截止时间，再重建单个面板服务。不要 `compose down` 整套服务，也不要顺手重启独立的节点内核或 nginx。面板/订阅可能短暂不可用；不能保证现有代理完全无感。
7. **分别验证三条路径**。检查正式容器实际 PHP、Octane/队列健康；直接通过 HTTPS 下载带规则的真实订阅，验证客户端格式和账户计量头；从外部用订阅中的节点发起小型 HTTPS 请求，再确认节点控制上报正常、计数可增长且用户配额/模板未改。HTTP 首页 200、节点 PID 未变或 YAML 语法正确，单独都不足以证明全部成功。记录面板失败采样窗口、耗时和未测试项。
8. **最后取消回滚并留记录**。全部通过才停用本次 timer，确认它未执行。回滚应切回已保留的旧镜像并继续使用当前持久数据库；普通镜像回退不得覆盖正在更新的用量。若涉及 schema 迁移，先设计兼容性与数据回退，不能假定旧代码可直接读取新库。旧镜像若含漏洞，只是临时可用性恢复手段，不代表修复完成。

下例只用于只读识别，将 `XBOARD_CONTAINER` 替换为实际容器名；完整 inspect 可能含敏感环境变量，不公开上传：

```bash
docker inspect XBOARD_CONTAINER --format '{{.Image}}'
docker exec XBOARD_CONTAINER php -v
docker exec XBOARD_CONTAINER php -m
docker exec -w /www XBOARD_CONTAINER composer check-platform-reqs --no-dev
```

**验收边界**：安全版本及可信来源、兼容性和业务探测是非破坏性验收证据，不等于已证明该部署可被利用，也不等于确认没有历史入侵。不要在服务用户的容器上运行 OOM 或远程执行 PoC。

**本次维护发现的两个陷阱**：从正在运行的容器 commit 的恢复镜像可能继承 `com.docker.compose.*` 标签。由它启动临时构建/测试容器时，覆盖为独立的 project/service 标签；切换前检查包含已停止容器在内的生产 Compose 成员，避免被误识别为同一个服务并产生名称冲突。另一个是 Redis socket：独立数据目录除了 socket 本身权限，还必须允许 PHP 用户遍历父目录；在私有宿主目录下匹配正式卷权限，不对整个生产目录宽泛 chmod。用户摘要也要排除 `t`、在线时间/数量、上下行等动态字段，避免将正常上报误判为身份或配额变化。

### 5.2 关闭不用的 PHP 原生上传进度

已经按旧版教程部署、需要交给另一个 Agent 修复时，先看[既有 VPS 分支判断、完成标准与 Prompt](07-existing-vps-security-repair.md)。不能把新机初始化步骤当作在用服务器的修复步骤。

**适用范围**：已升级到官方修复版本、确认应用不需要 PHP 原生会话上传进度的 XBoard 部署。这是补丁后的纵深防御，不替代 5.1 的安全更新。[PHP 官方建议](https://github.com/php/php-src/security/advisories/GHSA-6wmf-4rv5-p3rp)不需要该功能时可继续关闭它，并重启相关 worker。不要因为 SAPI 是 CLI、面板仅本机开放，或应用没有显式 `session_start()`，就判断原漏洞不适用。

**配置与边界**：仓库提供[无凭据 INI 模板](../templates/php-upload-progress-hardening.ini)：

```ini
session.upload_progress.enabled = Off
session.upload_progress.cleanup = On
```

这里只关闭原生会话的上传进度记录，不设置 `file_uploads=Off`，不更改 Laravel 会话驱动、原生序列化格式或用户登录凭据。若业务确实依赖原生上传进度，先评估替代方案，不盲目应用。不要把 `cleanup=On` 理解成上传期间从不写入会话数据，或所有反序列化问题都已被防住。

公开的“键名藏对象”分析还需核对读写格式是否混用、存储是否共享、后续解码入口及危险应用代码。不同格式混读的对象注入，不能直接当作两个内存安全 CVE 的补丁绕过；同样，官方版本号也不是对所有应用代码的安全担保。本节不提供利用脚本，不在生产运行 PoC。

#### 新机先准备持久文件

**执行位置：VPS 的私有应用目录**。已有容器时用 `docker exec XBOARD_CONTAINER php --ini` 确认实际扫描目录；新机尚未启动时，用固定镜像的一次性离线容器、覆盖 entrypoint 为 `php` 执行 `--ini`，不要为了检查而提前启动正式应用。本参考镜像使用 `/usr/local/etc/php/conf.d`；其他发行版或 FPM 部署要按实际路径调整，不能只修改宿主机 PHP。

以下命令在以 root 管理该示例目录的 Linux 主机执行。将 `REPO_DIR` 换成公开仓库克隆位置，`APP_DIR` 换成实际应用目录；已有目标文件时停止，先备份和比较，不能直接覆盖：

```bash
set -eu
REPO_DIR=/PATH/TO/VPS-Maintenance-Documentation
APP_DIR=/opt/Xboard
test -d "$APP_DIR"
test -f "$REPO_DIR/templates/php-upload-progress-hardening.ini"
test ! -e "$APP_DIR/.docker/php/zzzz-upload-progress-security.ini"
install -d -m 0755 "$APP_DIR/.docker/php"
install -m 0644 "$REPO_DIR/templates/php-upload-progress-hardening.ini" \
  "$APP_DIR/.docker/php/zzzz-upload-progress-security.ini"
```

[完整 Compose 参考](../templates/xboard.compose.yaml)已包含下面的单文件只读挂载。使用上游 Compose 的机器只合并这一项，保留已有 volumes、project name、端口、镜像和环境变量：

```yaml
services:
  xboard:
    volumes:
      - type: bind
        source: ./.docker/php/zzzz-upload-progress-security.ini
        target: /usr/local/etc/php/conf.d/zzzz-upload-progress-security.ini
        read_only: true
        bind:
          create_host_path: false
```

这是局部片段。不要把整个 INI 目录挂载过去遮住镜像的扩展配置。源文件必须先存在，`create_host_path: false` 用于拒绝缺失源路径，参见 [Docker Compose volumes](https://docs.docker.com/reference/compose-file/services/#volumes)。新机完成必要应用初始化后正常启动；初始化容器也应使用同一个加固后的 Compose。

#### 已有服务的变更流程

1. **备份并记录基线**：按第 2 节完成数据库在线备份，另存原 Compose、已有 INI、实际 Redis 数据备份、当前 image ID、容器启动时间、节点/nginx 状态、用户身份/配额和订阅模板摘要。备份放在仓库外，目录 0700、敏感文件 0600。
2. **先离线预检**：用当前精确 image ID 启动一次性容器，只挂载新 INI，覆盖 entrypoint 为 `php`，关闭网络并限制资源，运行下方检查。不要附带生产数据或队列。若镜像继承 Compose 标签，覆盖为独立的 project/service，不能让它成为生产服务成员。普通 CLI 检查不取代正式 Web 栈和业务验收。
3. **确认最小差异**：比较规范化 Compose，新旧差异只应是这一项只读挂载，不更换镜像、端口、密钥或数据卷。审阅配置级回滚脚本并设置有界延时任务；脚本校验本次变更哈希，拒绝覆盖之后的独立修改。服务名、Compose 文件名和私有备份路径以目标机为准。
4. **仅重建面板**：获得中断窗口授权后，保留当前镜像，使用 `docker compose --project-directory "$APP_DIR" -f "$APP_DIR/compose.yaml" up -d --no-deps --pull never xboard` 应用挂载。新增挂载不能只靠 `docker compose restart` 应用；不要 `compose down`，不重启独立的节点、nginx 或网络服务。记录面板/订阅短暂中断，不承诺现有代理完全无感。
5. **验收后取消回滚**：确认新容器启动、INI 实际加载、现有扩展仍在、挂载只读且镜像不变；通过 HTTPS 下载真实订阅并解析节点/DNS/组/规则；从外部明确经该节点访问小型测试端点，再查控制上报和计数，比较用户配额、模板未变。全部通过后才取消本次 timer，确认它未执行，留下时间点、采样窗口和未测项目。

下面将 `XBOARD_CONTAINER` 替换为实际容器名。`false` 布尔 INI 常返回空字符串，不要只接受文本 `Off`；脚本成功返回才算启动配置检查通过：

```bash
docker exec XBOARD_CONTAINER php --ini
docker exec XBOARD_CONTAINER php -r '
$enabled = ini_get("session.upload_progress.enabled");
$cleanup = ini_get("session.upload_progress.cleanup");
$off = $enabled === "" || $enabled === "0";
$on = $cleanup === "1";
echo json_encode(["php" => PHP_VERSION, "upload_progress_disabled" => $off,
    "cleanup_enabled" => $on]), PHP_EOL;
exit($off && $on ? 0 : 1);
'
```

还应核对 worker 进程确实被替换，没有命令行或应用代码重新覆盖设置；不能把新建 CLI 进程的值当作旧 worker 已更新的证据。不要为验证而临时公开 `phpinfo()` 或诊断接口。

#### 回滚与已验证边界

普通回滚只恢复本次 Compose/INI，再仅重建面板，**继续使用当前已修复 PHP 镜像和当前数据库/Redis**；不恢复旧用量、不降级 PHP。先检查是否有后续改动；若早先的镜像回滚脚本因 Compose 哈希变化而拒绝执行，应审阅配置回滚的先后顺序，不能删除哈希保护强行运行。

2026-10-21 的既有部署验收：相同 PHP 8.2.35 镜像加载上述配置，用户配额/模板不变，真实订阅成功，两个外部静态测试端点通过且控制上报继续；独立节点与 nginx 未重启，回滚计时器未执行。面板失败采样首尾相距约 24 秒，不是精确总中断时长或所有连接无损的证明。没有全量漏洞、历史入侵或长时间负载测试，也未在新 VPS 上重跑整套安装。

**已发布镜像不变**：这是外置启动 INI 和部署模板加固，没有重建、替换已发布 Release 或修改其 digest。只拉取旧镜像不会自动获得这份宿主机配置；新部署和已有服务器必须分别安装、加载并验收。实际备份位置、用户、密钥和日志仅留在私有记录中。

本次文档/模板检查已通过 INI 值、YAML 结构、真实 Compose 配置展开、缺少镜像时拒绝展开、两段 shell 示例语法、文件/锚点链接和已知隐私模式检查；未因此启动容器或更改生产服务。这些检查不等于在新机重跑部署，也不是完整秘密扫描或漏洞审计。

### 5.3 Linux TCP 内核漏洞

CVE-2026-98432 的检查与维护见[Linux TCP 安全更新](10-linux-tcp-security.md)，包含宿主机和容器 MPTCP、IP-options 过滤、持久化、延时回滚、真实转发与计量验收，以及维护 Agent 请求模板。内核正式更新需要单独安排重启窗口，不能把关闭 MPTCP 或更新 Xray 当作完整修复。

### 5.4 退役公网 8443 订阅入口

新链接使用默认 HTTPS 443 后，已保存的旧链接仍会访问 8443。关闭公网端口前，分别核对客户端、HTTP 跳转和其他服务；如果 443 在服务器内部仍转发到回环地址的 8443，保留这个内部监听。

如果还没接入 443，先核对端口归属和实际反向代理，再备份生效配置。单公网地址上，节点直接占用 443 时，不能让另一服务在同一地址再监听该端口。节点不能重启时，改用独立的 HTTPS 入口；要在同机按域名分流，则先安排可回滚的切换窗口。即使客户端节点地址不变，迁移节点的内部监听也可能让现有连接短暂重连。

1. 按生效的反向代理配置、监听和防火墙检查 IPv4、IPv6。找出仍使用旧端口的订阅、共享应用及重定向。共享访问日志若没记录入口端口，不能按文件名把所有成功请求算作公网 8443；访问日志关闭时，也不能凭一次零连接就认定无人使用。
2. 为客户端换成不带端口的 HTTPS 地址；通知使用者实际更新订阅地址。应用和跳转也要迁移并单独验证。迁移情况无法逐一核对时，可经授权在旧入口按正常刷新周期统计成功请求数，不保存来源地址、URL、参数或订阅凭据。
3. 用已授权的客户端从外部在 443 更新真实订阅，核对节点与规则，再通过原节点访问小型 HTTPS 测试端点。无凭据返回 403 或 404 只证明入口可达。若还有业务依赖，或订阅和转发尚未验收，先保留旧端口。
4. 备份本次涉及的配置和防火墙规则，准备只恢复这些改动的回滚。只限制公网 8443，不改节点、公网 443 或回环转发；从外部复测旧端口不可达、真实订阅与节点仍然正常。遇到异常时恢复原监听和防火墙规则，再从外部确认旧入口恢复。

已验证的一种做法是在现有防火墙体系内添加独立的公网入站规则，只隔离 8443，保留回环后端；给规则配置持久加载和单独回滚。用实际公网接口核对 IPv4、IPv6 和容器端口映射，不覆盖整机规则。若旧端口承载过应用，关口后还要用 443 验证已登录的状态查询和有权限的 API 只读请求；只测首页、端口或无凭据响应不算验收。

### 5.5 双节点错峰维护与真实转发验收

假设节点 A 同时提供面板和订阅，节点 B 通过管理隧道连接面板。两台分开重启。A 重启时，订阅和管理隧道可能短暂不可用；固定使用 A 的连接也可能中断。

**维护前**：约定开始时间、第二台最早开始时间和最晚重启时间。确认能从服务商控制台恢复，按[在线备份](#2-在线备份)保存数据和配置。分别核对两台的发行版、运行内核、候选包、磁盘空间和旧内核启动项。按下方方法先测两个节点，任一节点异常就暂缓维护。

| 阶段 | 操作 | 继续条件 |
| --- | --- | --- |
| 先维护 A | 按[内核更新步骤](10-linux-tcp-security.md#42-后续安全公告只升对应内核)模拟安装、核对变更范围，确认新旧启动项后按需重启 | SSH 恢复，`uname -r` 符合目标，面板、反向代理、节点服务及防护规则正常。重新拉取订阅，A 的真实转发和出口核验通过 |
| 再维护 B | 到约定时间先复测 A。确认 B 的管理隧道已恢复，再按 B 自己的发行版和内核系列更新 | B 启动版本正确，网卡、默认路由、管理隧道和节点服务正常。重新拉取订阅，先测 B，再复测 A |

**何时停止**：即使到了约定时间，只要 A 尚未通过验收，或剩余窗口不足以完成 B 的变更和恢复，就暂缓 B 的维护。若启动异常，保留另一台在线，按授权从控制台选择旧内核。不要为赶时间中断包管理器或在窗口外补重启。

#### 如何确认请求经过指定节点

1. 在两台服务器之外，用有权访问两个节点的测试账号刷新 HTTPS 订阅，保留证书校验。确认响应成功、配置可解析，且包含 A、B 两个节点及预期规则。不要使用上次缓存的配置。
2. 启动独立测试客户端，只加载本次下发的目标节点，保留订阅的 DNS 设置。让全部测试请求走该节点，关闭自动选择、故障转移和直连回退。不要切换日常客户端的代理。
3. 通过测试客户端的代理端口新建 HTTPS 连接，访问外部出口查询服务及小型测试页面。核对响应状态和出口是否符合该节点预先记录的出口。若两台共用出口，还需核对目标节点的独立转发计数等证据。
4. 每次换节点都关闭旧测试实例、重新建连。分别记录订阅结果、请求是否成功、出口是否匹配。超时、证书校验失败、出口不符或无法确认实际路径，均不能判为通过。仅有本机健康检查或延迟数值不足以验证真实转发。

## 6. 发布前检查

公开内容仅包括通用步骤、占位符、标准服务地址和无凭据模板。检查时不要把“公钥可以公开”理解成可以公开一套可用的订阅配置。

必须排除：真实 VPS 地址、可访问后台路径、客户名称 / 邮箱、密码、订阅 URL、UUID、REALITY 密钥、SSH 私钥、API token、数据库、备份、截图中的登录资料、本机绝对路径和未经脱敏的日志。

```bash
git status --short
git diff --cached --name-only
git diff --cached --check
git diff --cached
```

确认暂存文件只来自仓库白名单。再核对提交作者信息，避免个人真实邮箱被不经意公开；需要时使用账户的 GitHub noreply 邮箱。本仓库不存任何具体账户的私有部署记录。
