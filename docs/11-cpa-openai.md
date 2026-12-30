# 11. OpenAI CPA 维护

适用于已独立运行的 ChatGPT/Codex 网关。本文以 `cpa-gpt.service` 为例。先从服务单元确认程序路径和配置文件，和 Claude 网关分开维护。

## 账号怎么分配

下面是定制版 `8.1.32-idle-first.2` 的参考配置。已有服务升级时核对这些字段，保留原配置。

```yaml
routing:
  strategy: round-robin
  session-affinity: true
  session-affinity-ttl: 1h
  session-affinity-rebind-on: quota
```

- 同一会话再次调用同一模型时，优先复用原账号。请求结束后释放并发位置，保留会话绑定。重启会清空内存中的绑定。
- 新会话优先用空闲账号。全部繁忙时，先选活跃会话最少的账号，再按优先级和轮询选择。流式请求持续占用位置直到流结束。
- 空闲优先适用于本地轮询、启用会话亲和、候选全为可识别工作区的 Codex Team 账号。混入其他类型的候选时使用原生选择逻辑。
- 单一 Codex 提供方遇到 `503 server_is_overloaded` 时，在允许重试的范围内优先换工作区。找不到合适的其他工作区时按原策略重试。临时过载只影响本次请求，额度耗尽或授权失效可重新绑定。排查时按 `codex_route` 的 `retry=cross`、`retry=same` 分组，并检查响应是否完成。

## Responses WebSocket 与账号维护

以下针对 `8.1.32-idle-first.2` 的 Codex OAuth 文件账号。**客户端能连上 CPA，不代表 CPA 到上游也走 WebSocket。** 同一池里只有部分账号启用时，换账号后可能走不同的上游传输方式。

| 检查位置 | 作用 |
|---|---|
| 客户端 → Nginx → CPA | 客户端向 `GET /v1/responses` 发起升级。Nginx 到 CPA 使用 HTTP/1.1，传递 `Upgrade` 和 `Connection`，保留 API Key 鉴权。不要用 `aistudio` 的 `ws-auth` 判断 Codex 上游状态。 |
| CPA → Codex | 要让下游 Responses WebSocket 请求也使用上游 WebSocket，在对应账号 JSON **顶层**保留布尔字段 `"websockets": true`。它不是全局路由策略，也不要求新开端口。 |
| 普通 HTTP / SSE | HTTP 转上游 WebSocket 由独立字段 `http_to_websockets` 控制。只启用 `websockets` 时普通 HTTP 仍走 HTTP。请求体压缩、WebSocket 帧压缩和历史压缩也不是传输开关。 |

**新增、重新授权、重新启用或恢复备份后**，从当前服务实际加载的 `oauth.auth-dir` 核对启用中的 Codex 账号，分别统计启用数、开关为真的数量及例外。不要打印授权文件或把完整文件复制到其他账号。若需要修正，先私下备份并记录原字段是否存在，只改指定账号的目标字段，保持属主、权限和停用状态。回滚时仅恢复原字段或移除原先不存在的字段，不用旧文件覆盖已刷新的凭据。若需重启加载，按下文空闲检查执行，长连接会断开。

**验收分两段**：公网不带 Key 的升级请求应返回 401；带有效 Key 返回 101 只证明下游握手。经授权后用全新合成会话完成首轮，再在同一连接上用 `previous_response_id` 和增量输入续接，核对两轮结果。通过模拟上游的握手计数，或线上同一测试窗口内可归因的 `codex websockets: upstream connected` 事件核实上游传输。只记录聚合结果；没有上游证据时不要把 101 或续接成功写成上游已验证。

## 独立压缩返回 404

客户端仍调用 `POST /v1/responses/compact`。先区分反向代理、本机网关和上游返回的错误。用空请求、不带 Key 访问受保护的接口，应得到 401。只有带鉴权的合成请求才能验证压缩是否可用。

定制版先调用原生压缩接口。对 ChatGPT Codex OAuth 的原生 Responses 请求，只有默认上游压缩路径返回 404 且正文为 `{"detail":"Not Found"}` 时，才尝试用同一账号向 Responses 接口提交历史和 `compaction_trigger`。模型不存在、鉴权失败和限流保留原错误处理。只传父响应 ID 和增量时无法重建完整历史。

兼容路径要求返回一个完整的加密压缩项。普通文本或空压缩结果按失败处理。压缩会消耗模型用量，长历史还会多传输一次。调用方应直接使用压缩输出替换原历史，详见 [OpenAI 压缩指南](https://developers.openai.com/api/docs/guides/compaction/)。

## 从源码构建

在构建机上准备 Git、Go 1.26.10 和 Bash。从本维护仓库根目录执行。以下目标是 Linux x86-64。仅在干净的[上游源码](https://github.com/router-for-me/CLIProxyAPI/tree/bdfbde680ea9ab11d8d8565cf4dc451234caea05)上应用一次[累计补丁](../scripts/cpa/idle-first-compact-v8.1.32.patch)，其中已包含调度、跨工作区重试、压缩兼容和回归测试。

```bash
(
  set -eu
  patch="$PWD/scripts/cpa/idle-first-compact-v8.1.32.patch"
  echo "e3c76523f19a52a1607130813c50fa4096a1924c4740785b30e68a0c4c408549  $patch" | sha256sum -c -
  build=$(mktemp -d)
  echo "构建目录：$build"
  git clone --no-checkout https://github.com/router-for-me/CLIProxyAPI.git "$build"
  cd "$build"
  git checkout --detach bdfbde680ea9ab11d8d8565cf4dc451234caea05
  git apply --check "$patch"
  git apply --index "$patch"
  test "$(git write-tree)" = 0b820375ca86c81143ddc7a17029cafa3d1b3dd9
  export GOWORK=off CGO_ENABLED=0 GOTOOLCHAIN=local
  go test -mod=readonly -count=1 ./sdk/cliproxy/auth ./internal/runtime/executor ./sdk/api/handlers/openai
  GOOS=linux GOARCH=amd64 GOAMD64=v1 go build -mod=readonly -trimpath -buildvcs=false \
    -ldflags '-s -w -X main.Version=8.1.32-idle-first.2 -X main.Commit=bdfbde68-pe3c76523f19a -X main.BuildDate=2026-12-20T05:16:01Z' \
    -o cli-proxy-api ./cmd/server
  sha256sum cli-proxy-api
)
```

换上游版本时重新核对原生行为和补丁差异，更新版本标识及构建时间，重新测试。直接安装官方程序会丢失定制行为。

## 升级与回滚

1. 在 VPS 上对照 `systemctl show cpa-gpt -p MainPID -p FragmentPath`、`/proc/<PID>/exe` 和磁盘文件，核对架构、版本、SHA-256、属主和权限。记录每个 Key 可见的模型集合及账号启用状态。只在私有目录保存记录。
2. 将候选程序上传到与目标同一文件系统的独立目录，核对构建机与 VPS 的 SHA-256。检查在途请求、流式响应、WebSocket 和监听队列。无法确认空闲时延后切换。
3. 用 `cp -a` 备份原程序并校验。让候选文件沿用原属主和模式，切换前再查一次空闲状态与原件哈希。同盘原子替换后只执行 `systemctl restart cpa-gpt.service`。
4. 核实新 PID、运行文件与磁盘哈希、版本和重启次数。匿名访问模型列表应返回 401，各 Key 的模型集合、账号池、配置及权限应与切换前相同。
5. 出现回归时，将本次备份复制到同盘临时文件，核对旧版哈希和权限，原子换回，仅重启同一服务并重新验收。保留当前账号、配置和累计用量。

## 验证压缩与续接

先用模拟上游跑调度和错误分支。经授权后才做付费验收：

1. 新建合成会话，在历史首、中、尾各放一个随机值，再更新中间值。将完整历史提交给独立压缩接口。
2. 检查 HTTP 200、`object=response.compaction` 和有效的加密压缩项。只提交返回的 `output` 和新问题，省略旧 `previous_response_id`，要求复述三个最新值。
3. 用新响应 ID 增量修改首项，再用下一轮 ID 复查。三次答案都要匹配，且不能出现被替换的值。
4. 分别记录测试入口、模型、状态、token 用量和校验结果。回环测试只覆盖网关和上游；对外入口和真实客户端需分别验证。
