# keycloak-aws-cn

在 AWS 中国区宁夏 (cn-northwest-1) 一键部署轻量 Keycloak 26.8.4,作为 OIDC IdP,给 AgentCore Runtime 上的 Agent 和记忆服务 (mem0-agent-memory-cn) 签发/校验 token。
纯 CloudFormation + bash + python,不依赖 CDK、Docker Hub、本机 docker。

## 架构 (文字图)

```
 本机/客户端 (AllowedCidr) ─┐
 同 VPC 的 Agent / 记忆服务 ─┤ (VpcCidr)
                            ▼
                ALB (internet-facing | internal)  :80 [+ :443 填证书后]
                  │  /admin*, /realms/master* 仅 AllowedCidr, 其余来源 403
                  │  目标组 -> 8080;  健康检查 -> :9000 /health/ready
                  ▼
        ECS Fargate (x86_64, 1vCPU/2GB, `start --optimized`)
          镜像: 本栈 ECR (CodeBuild 构建: FROM quay.io/keycloak/keycloak:26.8.4 + kc.sh build)
          密码: SSM SecureString -> 任务定义 secrets
                  │ JDBC :5432
                  ▼
        Aurora PostgreSQL Serverless v2 (16.x, MinCapacity=0 自动暂停, DeletionPolicy Snapshot)

 构建: deploy.sh -> zip -> S3 桶 -> CodeBuild(standard:7.0, privileged) -> ECR
```

## 文件

| 路径 | 作用 |
|---|---|
| `template.yaml` | CloudFormation 模板 (S3/ECR/CodeBuild/SG/Aurora/ALB/ECS) |
| `docker/Dockerfile` | 优化镜像 |
| `scripts/deploy.sh` | 生成密码 → 建栈 → 构建镜像 → 启动任务 |
| `scripts/bootstrap_realm.py` | 幂等创建 realm/client/mapper/用户 |

## 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| VpcId / SubnetIds / VpcCidr | 必填 | 复用现有 VPC,至少两个不同 AZ 子网。VpcCidr 放行同 VPC 内的 Agent/记忆服务 |
| AllowedCidr | 必填 | 允许访问 ALB 与管理控制台的客户端 CIDR |
| AlbScheme | internet-facing | `internet-facing` / `internal` |
| EnableInternalAlb | true | 额外建一个 internal ALB (仅 VpcCidr 可访问,`/admin*` 与 `/realms/master*` 返回 403),给同 VPC 服务取 JWKS |
| HttpPort | 80 | HTTP 监听端口 (公网与内网 ALB 共用) |
| PublicHostname | 空 | 空=用 ALB DNS |
| CertificateArn | 空 | 空=仅 HTTP;非空必须同时填 PublicHostname |
| KeycloakVersion | 26.8.4 | 同时作为镜像 tag |
| DesiredCount | 1 | 任务数 |
| TaskCpu / TaskMemory | 1024 / 2048 | |
| AssignPublicIp | ENABLED | 无 NAT 时必须 ENABLED (拉 ECR/SSM) |
| DbEngineVersion | 16.13 | 宁夏可用 16.x: 16.8–16.16 |
| DbMinCapacity / DbMaxCapacity | 0 / 2 | ACU。0 会自动暂停,首次唤醒约 15 秒以上 |
| DbPassword | 由脚本传入 | NoEcho,来源 SSM `keycloak-cn-db-password` |

`deploy.sh` 的环境变量: `VPC_ID SUBNET_IDS VPC_CIDR ALLOWED_CIDR`(必填),`STACK REGION ALB_SCHEME HTTP_PORT PUBLIC_HOSTNAME CERTIFICATE_ARN DESIRED_COUNT DB_MIN_CAPACITY DB_MAX_CAPACITY ASSIGN_PUBLIC_IP KC_VERSION FORCE_BUILD=1`。

## 一键部署

```bash
export VPC_ID=vpc-0e53e1e6ae78f260a
export SUBNET_IDS=subnet-0532f8fd44bb85b91,subnet-03c482276ec592a29
export VPC_CIDR=10.99.0.0/16
export ALLOWED_CIDR=<你的出口IP>/32       # 你的出口 IP/32
./scripts/deploy.sh
```

脚本分三步: ① 栈不存在时先以 DesiredCount=0 建基础设施 (镜像还没有,不能起任务); ② CodeBuild 构建并推送镜像; ③ 以目标任务数更新栈,等服务稳定 (Aurora 唤醒 + Keycloak 启动,首次几分钟,健康检查宽限期 600s)。
SSM 中已有的密码会复用,重复运行安全。

## 初始化 realm

```bash
python3 scripts/bootstrap_realm.py
```

创建 realm `agents` (access token 15 分钟)、client `agent-app` (confidential, Direct Access Grants + Service Accounts)、audience mapper (`memory-api` 加入 aud)、用户 alice/bob。幂等,可重复运行。
(只需 python3 标准库 + aws CLI;不依赖 boto3。)

SSM 参数 (SecureString): `keycloak-cn-admin-password`、`keycloak-cn-db-password`、`keycloak-cn-agent-app-secret`、`keycloak-cn-user-alice`、`keycloak-cn-user-bob`。

## 取 token 示例

```bash
ISSUER=$(aws cloudformation describe-stacks --stack-name keycloak-cn --region cn-northwest-1 \
  --query "Stacks[0].Outputs[?OutputKey=='IssuerUrl'].OutputValue" --output text)
get() { aws ssm get-parameter --region cn-northwest-1 --with-decryption --name "$1" --query Parameter.Value --output text; }
curl -s "$ISSUER/protocol/openid-connect/token" \
  -d grant_type=password -d client_id=agent-app \
  --data-urlencode "client_secret=$(get keycloak-cn-agent-app-secret)" \
  -d username=alice --data-urlencode "password=$(get keycloak-cn-user-alice)" | jq -r .access_token
# 发现文档 / JWKS
curl -s "$ISSUER/.well-known/openid-configuration" | jq '{issuer,jwks_uri}'
```

下游配置: 记忆服务 `OIDC_ISSUER=<IssuerUrl>`;AgentCore Runtime `discoveryUrl=<IssuerUrl>/.well-known/openid-configuration`,allowedAudience `memory-api`,allowedClients `agent-app`。

注意: AgentCore Runtime 校验 JWT 时需要能访问 discoveryUrl/JWKS。当前是 HTTP + 带 AllowedCidr 的 ALB,AgentCore 托管侧的出口地址不在 AllowedCidr 内,可能取不到 JWKS;生产请使用 HTTPS 公网域名方案,并按需放开 `/realms/agents/*`。

## 过渡到 HTTPS (公网域名 + 备案)

架构不变,只改参数:

1. 域名完成 ICP 备案,在 ACM(中国区)申请/导入证书,或 IAM 上传服务器证书,拿到 ARN。
2. 重新部署:
   ```bash
   export PUBLIC_HOSTNAME=id.example.cn CERTIFICATE_ARN=arn:aws-cn:acm:cn-northwest-1:...:certificate/...
   ./scripts/deploy.sh
   ```
   模板会: 新增 443 HTTPS 监听 (及 /admin 限制规则、SG 443 规则);`KC_HOSTNAME=https://id.example.cn`;设置 `KC_HOSTNAME_BACKCHANNEL_DYNAMIC=true`。
3. DNS 把 `id.example.cn` CNAME 到 ALB DNS (输出 `AlbDnsName`)。
4. HTTP 监听仍保留转发。同 VPC 的内网服务可继续用 `http://<ALB DNS>/realms/agents/protocol/openid-connect/certs` 取 JWKS (backchannel 动态主机名),而 token 的 `iss` 是 `https://id.example.cn/realms/agents`。
5. **issuer 会变** (`http://<ALB DNS>/realms/agents` → `https://id.example.cn/realms/agents`),旧 token 失效。必须同步更新: 记忆服务 `OIDC_ISSUER`、AgentCore Runtime `discoveryUrl` (及已缓存的配置),重新签发 token。
6. 若要外部 (如 AgentCore) 访问,HTTPS 监听对 AllowedCidr/VpcCidr 之外仍被 ALB 安全组挡住;需要时把 `AllowedCidr` 改为 `0.0.0.0/0`,管理端点仍由监听规则限制为原 AllowedCidr 之外 403 (注意此时 AllowedCidr 也决定了管理员来源,建议另行拆分参数)。

## 内网入口 (同 VPC 取 JWKS)

同 VPC 的任务按公网 ALB DNS 访问时流量走 IGW,源地址是任务公网 IP,不在 VpcCidr 内,会被安全组拒绝。所以 `EnableInternalAlb=true` (默认) 时再建一个 internal ALB,ECS 服务同时挂两个目标组,安全组只放行 VpcCidr,监听规则把 `/admin*`、`/realms/master*` 挡成 403,只暴露 realm 的 OIDC 端点。

栈输出: `InternalBaseUrl` (`http://<internal alb dns>[:port]`)、`InternalJwksUrl` (`<InternalBaseUrl>/realms/agents/protocol/openid-connect/certs`)。issuer 不变,仍是公网地址 (`KC_HOSTNAME` 未改)。

记忆服务配置:

```
OIDC_ISSUER=<IssuerUrl>          # 公网 issuer, 须与 token 的 iss 完全一致
OIDC_JWKS_URL=<InternalJwksUrl>  # 内网取 JWKS
OIDC_AUDIENCE=memory-api
```

## 管理控制台访问控制

同一个 ALB 上有两层: ① 安全组只放行 AllowedCidr + VpcCidr;② 监听规则: `/admin*` 与 `/realms/master*` 仅源 IP ∈ AllowedCidr 时转发,其余 403 (所以 VPC 内的服务只能用 `agents` realm,不能碰管理端)。登录控制台: `<KeycloakUrl>/admin/`,用户 `admin`,密码在 SSM `keycloak-cn-admin-password`。

## 清理

```bash
aws cloudformation delete-stack --stack-name keycloak-cn --region cn-northwest-1
# S3 桶需先清空: aws s3 rm s3://keycloak-cn-build-<账号>-cn-northwest-1 --recursive
# ECR 仓库带 EmptyOnDelete,会自动清空。
```
Aurora 删除时会留一份最终快照 (DeletionPolicy Snapshot),不需要请手动删快照。SSM 参数不由栈管理:
`for n in admin-password db-password agent-app-secret user-alice user-bob; do aws ssm delete-parameter --name keycloak-cn-$n --region cn-northwest-1; done`
(DB 密码参数删了就无法用快照之外的方式复用,注意顺序。)

## 费用提示

- Fargate 1vCPU/2GB 常驻: 约 ¥0.5/小时量级 (按宁夏区当前价格核对)。
- ALB: 小时费 + LCU。
- Aurora Serverless v2 MinCapacity=0: 无请求约 5 分钟后暂停,暂停期不收计算费 (仍收存储);首次请求唤醒约 15 秒以上,期间 Keycloak 会连接重试/登录超时。要求稳定低延迟可把 DbMinCapacity 设 0.5。
- CodeBuild / S3 / ECR / CloudWatch Logs: 较少。
- 不用时可 `DESIRED_COUNT=0 ./scripts/deploy.sh` 停任务。

## 已知限制

- 默认 HTTP,token/密码明文传输;仅限测试与 VPC 内部使用。
- 镜像 tag 为 Keycloak 版本号;修改 Dockerfile 后用 `FORCE_BUILD=1 ./scripts/deploy.sh` 重建,再手动 force-new-deployment 任务。
- 多任务 (DesiredCount>1) 使用 Keycloak 默认 jdbc-ping 发现,SG 已放行 7800 自引用;未做压测。
- 单实例 Aurora (无只读副本)。
- HTTP 模式下 Keycloak 默认对非内网来源要求 HTTPS (`sslRequired=external`)。`bootstrap_realm.py` 在 URL 为 http:// 时,首次取 admin token 会带内网的 `X-Forwarded-For` 引导,并把 master 与 agents realm 设为 `sslRequired=none`;改用 HTTPS 后重跑脚本会把 agents 设回 `external` (master 需在控制台手动改回)。
- 验证: `python3 scripts/verify_tokens.py` (取 alice/bob token,只打印 claims,并检查 discovery/JWKS)。
- aud 中除 `memory-api` 外还有 Keycloak 默认的 `account` (realm roles audience resolve);记忆服务应校验 aud 包含 `memory-api`。
- 内网入口验证: 在同 VPC 用一次性 Fargate 任务访问 InternalBaseUrl,JWKS 返回 200 且 2 个 key,`/admin`、`/realms/master` 均 403。内网 ALB 仅 HTTP,JWKS 通过内网 Host 取到 (KC_HOSTNAME 为完整 URL,不影响 JWKS 端点响应)。
