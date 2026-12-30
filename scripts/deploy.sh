#!/usr/bin/env bash
# 一键部署 Keycloak (cn-northwest-1)。不会打印任何密码。
# 必填环境变量: VPC_ID SUBNET_IDS(逗号分隔) VPC_CIDR ALLOWED_CIDR
# 可选: STACK REGION ENABLE_INTERNAL_ALB ALB_SCHEME HTTP_PORT PUBLIC_HOSTNAME CERTIFICATE_ARN DESIRED_COUNT
#       DB_MIN_CAPACITY DB_MAX_CAPACITY ASSIGN_PUBLIC_IP KC_VERSION FORCE_BUILD=1
set -euo pipefail
cd "$(dirname "$0")/.."
STACK=${STACK:-keycloak-cn}
REGION=${REGION:-cn-northwest-1}
KC_VERSION=${KC_VERSION:-26.8.4}
DESIRED_COUNT=${DESIRED_COUNT:-1}
: "${VPC_ID:?}" "${SUBNET_IDS:?}" "${VPC_CIDR:?}" "${ALLOWED_CIDR:?}"
export AWS_DEFAULT_REGION=$REGION AWS_PAGER=""
ADMIN_PARAM=keycloak-cn-admin-password
DB_PARAM=keycloak-cn-db-password

ensure_secret() {  # name: 不存在才生成, 纯字母数字, 不回显
  if ! aws ssm get-parameter --name "$1" >/dev/null 2>&1; then
    local v; v=$(openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | head -c 32)
    local f; f=$(mktemp); chmod 600 "$f"
    printf '{"Name":"%s","Type":"SecureString","Value":"%s"}' "$1" "$v" > "$f"
    aws ssm put-parameter --cli-input-json "file://$f" >/dev/null; rm -f "$f"
    echo "created SSM parameter $1"
  fi
}
ensure_secret "$ADMIN_PARAM"
ensure_secret "$DB_PARAM"
DB_PASSWORD=$(aws ssm get-parameter --name "$DB_PARAM" --with-decryption --query Parameter.Value --output text)

out() { aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

deploy() {  # $1 = DesiredCount
  aws cloudformation deploy --stack-name "$STACK" --template-file template.yaml \
    --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
    --parameter-overrides \
      VpcId="$VPC_ID" VpcCidr="$VPC_CIDR" SubnetIds="$SUBNET_IDS" AllowedCidr="$ALLOWED_CIDR" \
      AlbScheme="${ALB_SCHEME:-internet-facing}" EnableInternalAlb="${ENABLE_INTERNAL_ALB:-true}" HttpPort="${HTTP_PORT:-80}" \
      PublicHostname="${PUBLIC_HOSTNAME:-}" CertificateArn="${CERTIFICATE_ARN:-}" \
      KeycloakVersion="$KC_VERSION" DesiredCount="$1" \
      AssignPublicIp="${ASSIGN_PUBLIC_IP:-ENABLED}" \
      DbMinCapacity="${DB_MIN_CAPACITY:-0}" DbMaxCapacity="${DB_MAX_CAPACITY:-2}" \
      DbPassword="$DB_PASSWORD"
}

image_exists() {
  aws ecr describe-images --repository-name "$STACK/keycloak" --image-ids imageTag="$KC_VERSION" >/dev/null 2>&1
}

build_image() {
  local bucket project tmp build_id status
  bucket=$(out BuildBucketName); project=$(out BuildProjectName)
  tmp=${KIROCREW_SCRATCH:-${TMPDIR:-/tmp}}/keycloak-src.zip
  rm -f "$tmp"
  python3 - "$tmp" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as z:
    z.write("docker/Dockerfile")
PY
  aws s3 cp "$tmp" "s3://$bucket/source.zip" --only-show-errors
  build_id=$(aws codebuild start-build --project-name "$project" --query build.id --output text)
  echo "CodeBuild started: $build_id"
  while :; do
    status=$(aws codebuild batch-get-builds --ids "$build_id" --query 'builds[0].buildStatus' --output text)
    [ "$status" = IN_PROGRESS ] || break
    sleep 15
  done
  echo "CodeBuild status: $status"
  [ "$status" = SUCCEEDED ] || { echo "查看日志: aws logs tail /codebuild/$STACK --region $REGION" >&2; exit 1; }
}

if ! aws cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
  echo "== 阶段1: 创建基础设施 (DesiredCount=0, 先不启动任务)"
  deploy 0
fi
if [ "${FORCE_BUILD:-0}" = 1 ] || ! image_exists; then
  echo "== 阶段2: 构建优化镜像"
  build_image
fi
echo "== 阶段3: 部署/更新 (DesiredCount=$DESIRED_COUNT), 等待服务稳定 (冷启动可能需要数分钟)"
deploy "$DESIRED_COUNT"
echo "StackStatus: $(aws cloudformation describe-stacks --stack-name "$STACK" --query 'Stacks[0].StackStatus' --output text)"
echo "KeycloakUrl: $(out KeycloakUrl)"
echo "Issuer:      $(out IssuerUrl)"
echo "下一步: python3 scripts/bootstrap_realm.py"
