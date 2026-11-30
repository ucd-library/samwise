#! /bin/bash

# Starts the local-dev-argonath stack: Open WebUI (prod LiteLLM) for testing
# the PDF remediation tool against prod argonath's remediation service.
#  1. bails if any other docker compose project is running
#  2. port-forwards argonath-prod svc/samwise-bridge to localhost:3100 in the
#     background, restarting it if it drops
#  3. docker compose up, then checks Open WebUI can reach the service
#
# Stop everything with cmds/local-dev-argonath/stop.sh

set -e

ROOT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd $ROOT_DIR/../..

COMPOSE_DIR=compose/local-dev-argonath
COMPOSE_FILE=$COMPOSE_DIR/compose.yaml
PROJECT=${SAMWISE_ARGONATH_COMPOSE_PROJECT:-samwise-argonath}
RUN_DIR=$COMPOSE_DIR/.run

ARGONATH_KUBECONFIG=${ARGONATH_KUBECONFIG:-$HOME/.kube/argonath-prod-microk8s-config}
ARGONATH_CONTEXT=${ARGONATH_CONTEXT:-argonath-prod-deploy-context}
ARGONATH_NAMESPACE=${ARGONATH_NAMESPACE:-argonath-prod}
# used to fetch the kubeconfig when it is missing (same as cork-kube init)
ARGONATH_GCP_PROJECT=argonath-508815
ARGONATH_KUBECONFIG_SECRET=libk8s-argonath-prod-deployer

KUBECTL="kubectl --kubeconfig $ARGONATH_KUBECONFIG --context $ARGONATH_CONTEXT -n $ARGONATH_NAMESPACE"

mkdir -p $RUN_DIR

# Returns 0 when something is listening on the given local port.
port_in_use() {
  lsof -nP -iTCP:$1 -sTCP:LISTEN >/dev/null 2>&1
}

# Returns 0 when the pid in the given file is alive.
pid_alive() {
  [[ -f $1 ]] && kill -0 $(cat $1) 2>/dev/null
}

# Starts a self-restarting kubectl port-forward in the background.
# Args: name, k8s service, local port, service port
start_forward() {
  local name=$1 svc=$2 port=$3 remote=$4
  local pidfile=$RUN_DIR/pf-$name.pid
  local logfile=$RUN_DIR/pf-$name.log

  if pid_alive $pidfile; then
    echo " - $name port-forward already running (pid $(cat $pidfile))"
    return
  fi
  if port_in_use $port; then
    echo "Port $port is already in use, can't port-forward $name:"
    lsof -nP -iTCP:$port -sTCP:LISTEN
    exit 1
  fi

  nohup bash -c "while true; do
    $KUBECTL port-forward --address 127.0.0.1 svc/$svc $port:$remote
    echo \"[\$(date)] port-forward exited, restarting in 2s\"
    sleep 2
  done" > $logfile 2>&1 &
  echo $! > $pidfile
  echo " - $name port-forward started (pid $!, log $logfile)"

  for i in $(seq 1 20); do
    if port_in_use $port; then return; fi
    sleep 0.5
  done
  echo "$name port-forward did not come up on port $port, see $logfile"
  exit 1
}

echo "Checking docker"
if ! docker info >/dev/null 2>&1; then
  echo "Docker is not running"
  exit 1
fi

OTHERS=$(docker compose ls -q | grep -vx "$PROJECT" || true)
if [[ -n "$OTHERS" ]]; then
  echo "Other docker compose projects are running, stop them first:"
  docker compose ls | grep -v "^$PROJECT "
  exit 1
fi

echo "Checking $COMPOSE_DIR/.env"
if [[ ! -f $COMPOSE_DIR/.env ]]; then
  echo "Missing $COMPOSE_DIR/.env, see $COMPOSE_DIR/README.md"
  exit 1
fi
if ! grep -q '^OPENAI_API_KEY=.\+' $COMPOSE_DIR/.env; then
  echo "Set OPENAI_API_KEY (a prod LiteLLM key) in $COMPOSE_DIR/.env"
  exit 1
fi

echo "Checking argonath-prod access"
if [[ ! -f $ARGONATH_KUBECONFIG ]]; then
  echo " - $ARGONATH_KUBECONFIG not found, fetching from secret $ARGONATH_KUBECONFIG_SECRET"
  gcloud secrets versions access latest \
    --secret=$ARGONATH_KUBECONFIG_SECRET \
    --project=$ARGONATH_GCP_PROJECT > $ARGONATH_KUBECONFIG
fi
if ! $KUBECTL --request-timeout=10s get svc samwise-bridge >/dev/null 2>&1; then
  echo "Can't find svc/samwise-bridge in argonath-prod. Are you on the VPN, and is it deployed"
  echo "(argonath-deployment kustomize/samwise-bridge)?"
  exit 1
fi

if [[ -z "$(docker compose ls -q | grep -x "$PROJECT")" ]]; then
  if port_in_use 8080; then
    echo "Port 8080 is already in use:"
    lsof -nP -iTCP:8080 -sTCP:LISTEN
    exit 1
  fi
fi

echo "Starting the argonath-prod samwise-bridge port-forward"
start_forward samwise-bridge samwise-bridge 3100 3000
if ! curl -sf localhost:3100/health >/dev/null; then
  echo "The remediation service isn't healthy, see $RUN_DIR/pf-samwise-bridge.log"
  exit 1
fi

echo "Starting compose project $PROJECT"
docker compose -f $COMPOSE_FILE -p $PROJECT up -d

echo "Waiting for Open WebUI"
for i in $(seq 1 90); do
  if curl -sf localhost:8080/health >/dev/null; then break; fi
  if [[ $i == 90 ]]; then
    echo "Open WebUI did not come up, check: docker compose -f $COMPOSE_FILE -p $PROJECT logs open-webui"
    exit 1
  fi
  sleep 1
done

# the tool reaches the port-forward through host.docker.internal
if ! docker compose -f $COMPOSE_FILE -p $PROJECT exec -T open-webui \
  curl -sf http://host.docker.internal:3100/health >/dev/null; then
  echo "WARNING: Open WebUI can't reach host.docker.internal:3100 (the remediation port-forward)"
fi

cat <<MSG

Running.
  Open WebUI:  http://localhost:8080
  Remediation: http://localhost:3100/health (argonath-prod, via port-forward)
  Logs:        docker compose -f $COMPOSE_FILE -p $PROJECT logs -f
  Stop:       cmds/local-dev-argonath/stop.sh  (add -v to also wipe Open WebUI data)

First run: import open-webui/tools/pdf_remediation.py in Workspace > Tools and set the valves
  ARGONATH_URL=http://host.docker.internal:3100
  API_KEY=<ARGONATH_API_KEY in $COMPOSE_DIR/.env>
MSG
