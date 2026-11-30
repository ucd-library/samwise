#! /bin/bash

# Stops the local-dev-argonath stack and its argonath-prod port-forwards.
# Extra args go to docker compose down, e.g. -v to wipe the Open WebUI volume.

ROOT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd $ROOT_DIR/../..

COMPOSE_DIR=compose/local-dev-argonath
PROJECT=${SAMWISE_ARGONATH_COMPOSE_PROJECT:-samwise-argonath}
RUN_DIR=$COMPOSE_DIR/.run

echo "Stopping compose project $PROJECT"
docker compose -f $COMPOSE_DIR/compose.yaml -p $PROJECT down "$@"

for pidfile in $RUN_DIR/pf-*.pid; do
  [[ -f $pidfile ]] || continue
  pid=$(cat $pidfile)
  if kill -0 $pid 2>/dev/null; then
    # stop the restart loop first, then its kubectl child
    children=$(pgrep -P $pid)
    kill $pid 2>/dev/null
    [[ -n "$children" ]] && kill $children 2>/dev/null
    echo "Stopped port-forward $(basename $pidfile .pid) (pid $pid)"
  fi
  rm -f $pidfile
done
