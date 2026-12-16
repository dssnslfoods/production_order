#!/bin/bash
# Deploy ระบบสแกนใบสั่งผลิต (Cloud Run + Firebase Hosting)
#
#   ./deploy.sh            deploy ทั้ง backend (Cloud Run) และหน้าเว็บ (Hosting)
#   ./deploy.sh api        deploy เฉพาะ backend
#   ./deploy.sh web        deploy เฉพาะหน้าเว็บ
#   ./deploy.sh set-key gemini|claude|openai|cron
#                          เปลี่ยนค่า key ใน Secret Manager แล้วให้ Cloud Run ใช้ค่าใหม่
#
# สคริปต์นี้ "ไม่แตะ" env, secret, memory, CPU หรือ timeout ของ Cloud Run เลย
# gcloud run deploy --source แบบไม่ใส่ flag เหล่านี้ จะคงค่าเดิมของ service ไว้ทั้งหมด
# (เวอร์ชันเก่าของสคริปต์ใช้ --set-env-vars ซึ่งเขียนทับ env ทั้งชุด: secret ที่ผูกไว้
#  กลายเป็นข้อความธรรมดา และค่าอย่าง CRON_SECRET / SA_EMAIL หายไป)
#
# API key ไม่เคยอยู่ในไฟล์ใด ๆ: เก็บใน Secret Manager และเปลี่ยนด้วย set-key เท่านั้น
set -euo pipefail
cd "$(dirname "$0")"

# ค่าเริ่มต้นของระบบจริง เปลี่ยนได้ใน config.env (ไม่บังคับต้องมีไฟล์)
PROJECT_ID="production-order-3bbf7"
REGION="asia-southeast1"
SERVICE="production-order-api"
FIREBASE_ACCOUNT=""          # บัญชี firebase CLI ที่เข้าถึงโปรเจกต์ได้ ถ้าไม่ใช่บัญชีที่ active อยู่
ALLOW_DIRTY="${ALLOW_DIRTY:-0}"
if [ -f config.env ]; then set -a; source config.env; set +a; fi

GC=(--project "$PROJECT_ID")
echo "เป้าหมาย: project=$PROJECT_ID service=$SERVICE region=$REGION"
RUN=(--region "$REGION" "${GC[@]}")

die(){ echo "✗ $*" >&2; exit 1; }

# env ของ Cloud Run ที่เป็นความลับ -> ชื่อ secret ใน Secret Manager
secret_for(){
  case "$1" in
    gemini) echo "GEMINI_API_KEY gemini-api-key" ;;
    claude) echo "CLAUDE_API_KEY claude-api-key" ;;
    openai) echo "OPENAI_API_KEY openai-api-key" ;;
    cron)   echo "CRON_SECRET cron-secret" ;;
    *) die "ไม่รู้จัก key '$1' (ใช้ gemini, claude, openai หรือ cron)" ;;
  esac
}

# Deploy ได้เฉพาะ main ที่ตรงกับ GitHub และไม่มีไฟล์แก้ค้าง: production ต้องเท่ากับ main เสมอ
require_clean_main(){
  [ "$ALLOW_DIRTY" = "1" ] && { echo "! ALLOW_DIRTY=1: ข้ามการตรวจ main"; return; }
  git fetch --quiet origin main
  # The commit is what matters, not the branch name: a worktree made with
  # `git worktree add <dir> origin/main` is on a detached HEAD at that commit.
  [ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] \
    || die "โค้ดที่จะ deploy ไม่ใช่ origin/main ล่าสุด — git pull หรือใช้ git worktree add <dir> origin/main"
  [ -z "$(git status --porcelain -- .)" ] || die "มีไฟล์แก้ค้างใน firebase_scanner/ — deploy จาก worktree ที่สะอาดแทน"
  echo "✓ deploy จาก origin/main $(git rev-parse --short HEAD)"
}

# หลัง deploy: key ต้องยังเป็น secret อยู่ ไม่ใช่ข้อความธรรมดา
check_secrets(){
  local plain
  plain=$(gcloud run services describe "$SERVICE" "${RUN[@]}" --format=json | python3 -c '
import json, sys
env = json.load(sys.stdin)["spec"]["template"]["spec"]["containers"][0].get("env", [])
names = ("GEMINI_API_KEY", "CLAUDE_API_KEY", "OPENAI_API_KEY", "CRON_SECRET")
bad = [e["name"] for e in env if e["name"] in names and "valueFrom" not in e]
have = {e["name"] for e in env}
# The scanner cannot run without these two; a deploy that dropped them must not pass.
bad += [n + "(หายไป)" for n in ("GEMINI_API_KEY", "CRON_SECRET") if n not in have]
print(" ".join(bad))')
  [ -z "$plain" ] || die "env ของ key ผิดปกติ (เป็นข้อความธรรมดาหรือหายไป): $plain — ใช้ ./deploy.sh set-key"
  echo "✓ key ทั้งหมดของ $SERVICE อ่านจาก Secret Manager"
}

deploy_api(){
  echo "== deploy backend → Cloud Run ($SERVICE) @ $REGION =="
  # ไม่ใส่ --set-env-vars / --update-secrets / --memory / --cpu / --timeout: คงค่าเดิมทั้งหมด
  gcloud run deploy "$SERVICE" --source server "${RUN[@]}" --quiet
  check_secrets
}

deploy_web(){
  echo "== deploy หน้าเว็บ → Firebase Hosting =="
  local acct=()
  [ -n "$FIREBASE_ACCOUNT" ] && acct=(--account "$FIREBASE_ACCOUNT")
  # ${acct[@]+...}: an empty array is "unbound" under set -u in macOS's bash 3.2
  firebase deploy --only hosting --project "$PROJECT_ID" ${acct[@]+"${acct[@]}"}
}

set_key(){
  local pair env_name secret
  pair=$(secret_for "${1:-}") || exit 1
  read -r env_name secret <<<"$pair"
  if ! gcloud secrets describe "$secret" "${GC[@]}" >/dev/null 2>&1; then
    echo "== สร้าง secret $secret =="
    gcloud secrets create "$secret" "${GC[@]}" --replication-policy automatic
  fi
  # Every time, not only on creation: a run that stopped between the two steps
  # must not leave a secret the service cannot read.
  local sa num
  sa=$(gcloud run services describe "$SERVICE" "${RUN[@]}" --format='value(spec.template.spec.serviceAccountName)')
  if [ -z "$sa" ]; then   # no account set: Cloud Run runs as the default compute account
    num=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
    sa="$num-compute@developer.gserviceaccount.com"
  fi
  [ -n "${sa%%-compute@*}" ] || die "หา service account ของ $SERVICE ไม่ได้"
  gcloud secrets add-iam-policy-binding "$secret" "${GC[@]}" \
    --member "serviceAccount:$sa" --role roles/secretmanager.secretAccessor >/dev/null
  local value=""
  if [ "$secret" = "cron-secret" ]; then
    value=$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')
  else
    # -s: ไม่แสดง key บนจอ และไม่เข้าไปอยู่ในประวัติคำสั่ง
    read -rsp "วาง $env_name ใหม่ แล้วกด Enter: " value; echo
  fi
  [ -n "$value" ] || die "ไม่ได้ใส่ค่า"
  local jobs=""
  if [ "$secret" = "cron-secret" ]; then
    # Found before anything changes, in its own assignment so a failure stops
    # the script: a loop over a failed $(...) would just run zero times.
    jobs=$(gcloud scheduler jobs list --location "$REGION" "${GC[@]}" \
             --filter='httpTarget.uri:/api/cron/process' --format='value(name)')
    [ -n "$jobs" ] || die "ไม่พบ Cloud Scheduler job ที่เรียก /api/cron/process ใน $REGION — ยังไม่ได้เปลี่ยนอะไร"
  fi
  local version
  version=$(printf '%s' "$value" | gcloud secrets versions add "$secret" "${GC[@]}" \
            --data-file=- --format='value(name)' | sed 's#.*/##')
  [ -n "$version" ] || die "เพิ่มเวอร์ชันของ $secret ไม่สำเร็จ"
  echo "✓ เพิ่ม $secret เวอร์ชัน $version"
  # ผูกกับเลขเวอร์ชัน: รู้แน่ว่า revision ไหนใช้ค่าไหน และ Cloud Run สร้าง revision ใหม่ให้ทันที
  gcloud run services update "$SERVICE" "${RUN[@]}" --quiet \
    --update-secrets "$env_name=$secret:$version"
  if [ "$secret" = "cron-secret" ]; then
    # From here Cloud Run expects the new value: if updating Scheduler fails,
    # every scheduled scan is refused until both sides match again.
    trap 'echo "✗ Cloud Run ใช้ cron-secret เวอร์ชัน $version แล้ว แต่ Cloud Scheduler ยังส่งค่าเก่า — รอบสแกนอัตโนมัติจะถูกปฏิเสธ รัน ./deploy.sh set-key cron อีกครั้งเพื่อให้ตรงกัน" >&2' ERR
    local job
    for job in $jobs; do
      gcloud scheduler jobs update http "${job##*/}" --location "$REGION" "${GC[@]}" \
        --update-headers "X-Cron-Key=$value" --format='value(state)' >/dev/null
      echo "✓ อัปเดต header ของ scheduler ${job##*/}"
    done
    trap - ERR
  fi
  value=""
  check_secrets
  echo "  ตรวจแล้วใช้ได้ ค่อยปิดเวอร์ชันเก่า: gcloud secrets versions disable <เลข> --secret $secret --project $PROJECT_ID"
}

case "${1:-all}" in
  all)     require_clean_main; deploy_api; deploy_web ;;
  api)     require_clean_main; deploy_api ;;
  web)     require_clean_main; deploy_web ;;
  set-key) set_key "${2:-}" ;;
  *)       die "ใช้: ./deploy.sh [all|api|web|set-key <gemini|claude|openai|cron>]" ;;
esac

echo ""
echo "✓ เสร็จ — เว็บ: https://$PROJECT_ID.web.app"
