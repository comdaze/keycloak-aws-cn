#!/usr/bin/env bash
# 清理 Keycloak 栈。只用 aws CLI。不会打印密码。
# 可选: STACK REGION DELETE_SNAPSHOT=yes (删 Aurora 最终快照) DELETE_SSM=yes (删 keycloak-cn-* SSM 参数)
set -euo pipefail
STACK=${STACK:-keycloak-cn}
REGION=${REGION:-cn-northwest-1}
export AWS_DEFAULT_REGION=$REGION AWS_PAGER=""

out() { aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

if aws cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
  BUCKET=$(out BuildBucketName)
  [ -n "$BUCKET" ] && [ "$BUCKET" != None ] && aws s3 rm "s3://$BUCKET" --recursive --only-show-errors || true
  # ECR 仓库为 EmptyOnDelete, 栈删除时自动清空; 这里先清一遍以防万一
  IDS=$(aws ecr list-images --repository-name "$STACK/keycloak" --query 'imageIds[*]' --output json 2>/dev/null || echo '[]')
  [ "$IDS" != "[]" ] && aws ecr batch-delete-image --repository-name "$STACK/keycloak" --image-ids "$IDS" >/dev/null || true
  aws cloudformation delete-stack --stack-name "$STACK"
  echo "等待栈删除..."
  aws cloudformation wait stack-delete-complete --stack-name "$STACK"
  echo "栈已删除"
else
  echo "栈 $STACK 不存在, 跳过"
fi

if [ "${DELETE_SNAPSHOT:-no}" = yes ]; then
  # DeletionPolicy Snapshot 产生的最终快照: <栈名>-snapshot-dbcluster-<随机>
  for s in $(aws rds describe-db-cluster-snapshots --snapshot-type manual \
      --query "DBClusterSnapshots[?starts_with(DBClusterSnapshotIdentifier,'$STACK-snapshot-dbcluster-')].DBClusterSnapshotIdentifier" --output text); do
    aws rds delete-db-cluster-snapshot --db-cluster-snapshot-identifier "$s" >/dev/null && echo "已删除快照 $s"
  done
fi
if [ "${DELETE_SSM:-no}" = yes ]; then
  for n in admin-password db-password agent-app-secret user-alice user-bob; do
    aws ssm delete-parameter --name "keycloak-cn-$n" 2>/dev/null && echo "已删除 SSM keycloak-cn-$n" || true
  done
fi
