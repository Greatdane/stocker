#!/usr/bin/env bash
# Runs a stocker image for real, the way the README tells its reader to, and says
# row by row whether it did what the README says.
#
#   docker build -t stocker:check --build-arg VERSION=0.1.0 .
#   scripts/docker_check.sh stocker:check 8765
#
#   scripts/docker_check.sh IMAGE [PORT]
#
# IMAGE is an image that is already on this machine: nothing is pulled, pushed or
# logged in to. Every container is started with --pull=never, and Compose with
# pull_policy: never, so an image that is not here is an error, never a download.
# PORT is the port on 127.0.0.1 that stocker is published on (8765 unless told).
# 7865 is refused: it is stocker's own port, the one a stocker in use is on. 8080 is
# refused too: other programs are on it on many machines.
#
# DOCKER_CHECK_ROWS names the rows to run, separated by spaces: "1 2 3 4". Left
# unset, all ten run. They run in order, whatever order they are named in.
#
#    1  the README's single-machine `docker run` answers, and Docker calls it healthy
#    2  it runs as user 1000, not root, and its database is its owner's alone
#    3  it serves the pages, the stylesheet, the scripts, the fonts and the licences
#    4  it holds nothing that is only for building or testing it
#    5  the README's Compose commands bring it up, and a password hash closes it
#    6  `--user 99:100` on a folder that user owns
#    7  `--user 99:100` on a folder that user cannot write in: one sentence, no restart loop
#    8  a backup, more trades, and the README's three commands of a restore
#    9  `docker stop` ends it cleanly
#   10  the image builds for amd64 and arm64, and the amd64 one runs
#
# Each row prints `ok N …` or `FAILED N …` on standard output, and nothing else is
# printed there. The exit code is 0 only when every row that ran passed, 1 when one
# failed, 2 when the script was not given what it needs.
#
# Every container is on the made-up prices (STOCKER_PROVIDER=fake): no real source
# is asked. One port is used: rows 5 and 8 need it for Compose, so the container of
# rows 1 to 4 is stopped before them, the way row 9 stops it, and row 9 says how
# that went.
#
# No STOCKER_ variable of the shell it is run from reaches a container: they are all
# dropped at the start. Compose would otherwise take them before the .env that rows 5
# and 8 write, and a password hash left in the shell would be the one tested.
#
# Everything it makes is named `stocker-check-<run>…`: containers, volumes, the
# Compose project and its network, the image of row 10, and a folder under TMPDIR.
# All of it is removed when the script ends, however it ends, and nothing else on
# the machine is touched.

set -euo pipefail

ALL_ROWS="1 2 3 4 5 6 7 8 9 10"

refuse() {
    echo "docker_check.sh: $1" >&2
    echo "usage: [DOCKER_CHECK_ROWS=\"1 2 …\"] scripts/docker_check.sh IMAGE [PORT]" >&2
    exit 2
}

[ "$#" -ge 1 ] && [ "$#" -le 2 ] || refuse "give the image to run, and at most a port"
IMAGE=$1
PORT=${2:-8765}
[ -n "$IMAGE" ] || refuse "give the image to run"
case "$IMAGE" in -*) refuse "\"$IMAGE\" is not the name of an image" ;; esac
case "$PORT" in '' | *[!0-9]*) refuse "the port has to be a number, not \"$PORT\"" ;; esac
[ "${#PORT}" -le 6 ] || refuse "there is no port $PORT"
PORT=$((10#$PORT))
[ "$PORT" -ne 7865 ] || refuse "port 7865 is refused: a stocker in use is on it. Give another."
[ "$PORT" -ne 8080 ] || refuse "port 8080 is refused: another program may be on it. Give another."
[ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || refuse "there is no port $PORT"

ROWS=${DOCKER_CHECK_ROWS-$ALL_ROWS}
[ -n "${ROWS// /}" ] || refuse "DOCKER_CHECK_ROWS names no row"
for row in $ROWS; do
    case "$row" in
        1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10) ;;
        *) refuse "there is no row \"$row\": the rows are $ALL_ROWS" ;;
    esac
done
case "$ROWS" in *[!0-9\ ]*) refuse "DOCKER_CHECK_ROWS is row numbers and spaces" ;; esac

wanted() {
    local row
    for row in $ROWS; do
        [ "$row" = "$1" ] && return 0
    done
    return 1
}

# Compose reads the shell before the .env beside its file. Rows 5 and 8 set stocker by
# that .env, so nothing of the shell's own is left for Compose to find; STOCKER_IMAGE
# is set again, to the image given, where Compose is started.
for name in $(compgen -v STOCKER_ || true); do
    unset "$name"
done

ROOT=$(cd "$(dirname "$0")/.." && pwd)
SELF="$ROOT/scripts/docker_check.sh"
RUN="$$-$RANDOM"
PREFIX="stocker-check-$RUN"
BASE="http://127.0.0.1:$PORT"

# What is made, by name. Cleaning up removes these names and no others.
MAIN="$PREFIX-main"
OWNED="$PREFIX-owned"
CLOSED="$PREFIX-closed"
LOOPING="$PREFIX-looping"
HELPER="$PREFIX-helper"
OWNED_VOLUME="$PREFIX-owned-data"
CLOSED_VOLUME="$PREFIX-closed-data"
OTHER_PLATFORM_IMAGE="$PREFIX:amd64"
export COMPOSE_PROJECT_NAME="$PREFIX"

WORK=$(mktemp -d "${TMPDIR:-/tmp}/stocker-check-XXXXXX") || refuse "no temp folder could be made"
WORK=$(cd "$WORK" && pwd -P)
LOG="$WORK/log"
: >"$LOG"

MADE_CONTAINERS=""
MADE_VOLUMES=""
MADE_IMAGE=""
COMPOSE_MADE=""
FOLDERS_GIVEN=""
MAIN_STATE=""      # "", up, failed, stopped
COMPOSE_STATE=""   # "", up, failed, down
STOP_SAID=""       # what went wrong when the main container was stopped, if anything
WHY=""
FAILED=0

cleanup() {
    local status=$? name
    trap - EXIT INT TERM HUP
    {
        # Each step is tried whatever the one before it did: one that fails must not
        # leave the rest behind.
        if [ -n "$COMPOSE_MADE" ]; then
            (cd "$WORK/compose" && docker compose down --volumes --remove-orphans --timeout 5) || true
        fi
        for name in $MADE_CONTAINERS; do
            docker rm --force --volumes "$name" || true
        done
        for name in $MADE_VOLUMES; do
            docker volume rm --force "$name" || true
        done
        if [ -n "$MADE_IMAGE" ]; then
            docker rmi --force "$MADE_IMAGE" || true
        fi
        # On Linux the data folders were given to user 1000, and only root can take
        # them back: a container does it, as a container gave them.
        if [ -n "$FOLDERS_GIVEN" ]; then
            docker run --rm --pull=never --name "$HELPER" --user 0:0 -v "$WORK":/work "$IMAGE" \
                chown -R "$(id -u):$(id -g)" /work || true
        fi
    } >/dev/null 2>&1
    case "$WORK" in
        */stocker-check-??????) rm -rf "$WORK" || true ;;
    esac
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

# --- small tools -----------------------------------------------------------

# Run a command with what it prints kept in the log, off the row lines.
quiet() {
    "$@" >>"$LOG" 2>&1 </dev/null
}

fail() {
    WHY=$1
    return 1
}

# The status code of a GET, and where it sends the browser on. Never follows.
status_of() {
    curl --silent --noproxy '*' --max-time 10 --output /dev/null \
        --write-out '%{http_code}' "$BASE$1" 2>>"$LOG"
}

location_of() {
    curl --silent --noproxy '*' --max-time 10 --output /dev/null \
        --write-out '%{redirect_url}' "$BASE$1" 2>>"$LOG"
}

body_of() {
    curl --silent --noproxy '*' --max-time 10 "$BASE$1" 2>>"$LOG"
}

# wait_until SECONDS COMMAND…: try the command once a second until it succeeds.
wait_until() {
    local limit=$1 start=$SECONDS
    shift
    until "$@"; do
        [ $((SECONDS - start)) -lt "$limit" ] || return 1
        sleep 1
    done
}

answers() {
    [ "$(body_of /healthz)" = '{"status":"ok"}' ]
}

health_of() {
    docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$1" 2>>"$LOG"
}

is_healthy() {
    [ "$(health_of "$1")" = "healthy" ]
}

has_exited() {
    [ "$(docker inspect --format '{{.State.Status}}' "$1" 2>>"$LOG")" = "exited" ]
}

# A new stocker, and open: its first page sends it to its first steps, which answer.
sends_to_setup() {
    [ "$(status_of /)" = 303 ] && [ "$(location_of /)" = "$BASE/setup" ] &&
        [ "$(status_of /setup)" = 200 ]
}

page_says() {
    body_of "$1" | grep --quiet --fixed-strings -- "$2"
}

# The README's `sudo chown 1000:1000 data`, by a root container instead of sudo.
give_folder() {
    FOLDERS_GIVEN=yes
    quiet docker run --rm --pull=never --name "$HELPER" --user 0:0 -v "$1":/data "$IMAGE" chown "$2" /data
}

# A named volume whose /data belongs to the user given, closed to everyone else, as
# a folder on a server would be. It is mounted with `nocopy` wherever it is used:
# Docker otherwise copies the image's own /data, and its owner 1000, into a volume
# that is still empty each time one is mounted, and the chown would be undone.
make_volume() {
    MADE_VOLUMES="$MADE_VOLUMES $1"
    quiet docker volume create "$1" || return 1
    quiet docker run --rm --pull=never --name "$HELPER" --user 0:0 -v "$1":/data:nocopy "$IMAGE" \
        sh -c "chown $2 /data && chmod 700 /data"
}

# --- the container of rows 1 to 4, and 9 -------------------------------------

# The README's command for a single machine, with the name, the port and the image
# changed, and the made-up prices asked for.
start_main() {
    case "$MAIN_STATE" in
        up) return 0 ;;
        failed | stopped) return 1 ;;
    esac
    MAIN_STATE=failed
    mkdir "$WORK/main" && cd "$WORK/main" || return 1
    mkdir -p data && chmod 700 data
    give_folder "$PWD/data" 1000:1000 || return 1
    MADE_CONTAINERS="$MADE_CONTAINERS $MAIN"
    quiet docker run -d --pull=never --name "$MAIN" --restart unless-stopped \
        -e STOCKER_PROVIDER=fake \
        -p "127.0.0.1:$PORT:7865" -v "$PWD/data":/data "$IMAGE" || return 1
    MAIN_STATE=up
}

need_main() {
    start_main || fail "the container could not be started"
}

in_main() {
    docker exec "$MAIN" "$@" 2>>"$LOG"
}

# `docker stop`, timed. Row 9 says how it went; rows 5, 8 and 10 need the port it holds.
stop_main() {
    [ "$MAIN_STATE" = up ] || return 0
    MAIN_STATE=stopped
    local start=$SECONDS took code killed last
    quiet docker stop "$MAIN"
    took=$((SECONDS - start))
    code=$(docker inspect --format '{{.State.ExitCode}}' "$MAIN" 2>>"$LOG")
    killed=$(docker inspect --format '{{.State.OOMKilled}}' "$MAIN" 2>>"$LOG")
    last=$(docker logs --tail 40 "$MAIN" 2>&1)
    if [ "$took" -ge 10 ]; then
        STOP_SAID="it took $took s to stop, so Docker killed it"
    elif [ "$code" != 0 ]; then
        STOP_SAID="it exited with code $code, not 0"
    elif [ "$killed" != false ]; then
        STOP_SAID="it was killed for want of memory"
    elif printf '%s\n' "$last" | grep --quiet --fixed-strings 'Traceback'; then
        STOP_SAID="its log ends with a traceback"
    fi
    STOP_TOOK=$took
}

# --- Compose, for rows 5 and 8 ------------------------------------------------

compose() {
    (cd "$WORK/compose" && docker compose "$@")
}

# The README's Compose commands, in a copy of docker-compose.yml that is not changed.
# The file beside it moves the port off 7865 and asks for the made-up prices: the
# repository's own file publishes 7865 and hands on no STOCKER_PROVIDER.
start_compose() {
    case "$COMPOSE_STATE" in
        up) return 0 ;;
        failed | down) return 1 ;;
    esac
    COMPOSE_STATE=failed
    stop_main
    mkdir "$WORK/compose" && cd "$WORK/compose" || return 1
    cp "$ROOT/docker-compose.yml" docker-compose.yml || return 1
    cat >compose.override.yml <<EOF
services:
  stocker:
    pull_policy: never
    ports: !override ["127.0.0.1:$PORT:7865"]
    environment: {STOCKER_PROVIDER: fake}
EOF
    export STOCKER_IMAGE="$IMAGE"
    mkdir -p data && chmod 700 data
    give_folder "$PWD/data" 1000:1000 || return 1
    # Before anything is started: what Compose makes of the two files has to publish
    # the port asked for and no other, on this machine alone, on the made-up prices.
    local made published
    made=$(docker compose config 2>>"$LOG") || return 1
    published=$(printf '%s\n' "$made" | grep --extended-regexp '^ +published:' | tr -d ' "')
    [ "$published" = "published:$PORT" ] || return 1
    printf '%s\n' "$made" | grep --quiet --extended-regexp '^ +host_ip: "?127\.0\.0\.1"?$' || return 1
    printf '%s\n' "$made" | grep --quiet --extended-regexp '^ +STOCKER_PROVIDER: "?fake"?$' || return 1
    printf '%s\n' "$made" | grep --quiet --fixed-strings "image: $IMAGE" || return 1
    COMPOSE_MADE=yes
    quiet docker compose up -d || return 1
    COMPOSE_STATE=up
}

need_compose() {
    start_compose || fail "Compose could not bring stocker up on port $PORT with the made-up prices"
}

stop_compose() {
    [ "$COMPOSE_STATE" = up ] || return 0
    COMPOSE_STATE=down
    quiet compose down --volumes --remove-orphans --timeout 10
}

in_compose() {
    compose exec -T stocker "$@" 2>>"$LOG" </dev/null
}

# --- the rows ------------------------------------------------------------------

row_1() {
    need_main || return 1
    wait_until 60 answers || fail "/healthz did not answer {\"status\":\"ok\"} within 60 s" || return 1
    wait_until 90 is_healthy "$MAIN" || fail "Docker did not call it healthy within 90 s"
}

row_2() {
    need_main || return 1
    wait_until 60 answers || fail "it did not answer" || return 1
    local user process mode
    user=$(in_main id -u)
    [ "$user" = 1000 ] || fail "id -u is \"$user\", not 1000" || return 1
    # The process itself, not only what `docker exec` is given.
    process=$(in_main sh -c "awk '/^Uid:/ {print \$2, \$3}' /proc/1/status")
    [ "$process" = "1000 1000" ] || fail "stocker runs as user \"$process\", not 1000" || return 1
    mode=$(in_main stat -c '%a %u' /data/stocker.db)
    [ "$mode" = "600 1000" ] || fail "/data/stocker.db is \"$mode\", not mode 600 of user 1000"
}

row_3() {
    need_main || return 1
    wait_until 60 answers || fail "it did not answer" || return 1
    local path code static sums name wanted_sum served
    # A new stocker's first page sends it to its first steps; once something is set,
    # the first page is the dashboard itself.
    sends_to_setup || fail "/ on a new stocker does not send it to /setup" || return 1
    in_main stocker settings display-currency GBP >>"$LOG" ||
        fail "a setting could not be stored" || return 1
    for path in / /setup /static/css/app.css; do
        code=$(status_of "$path")
        [ "$code" = 200 ] || fail "$path answered $code, not 200" || return 1
    done
    [ -n "$(body_of /static/css/app.css)" ] || fail "the stylesheet is empty" || return 1
    # Each script and font is the file its CHECKSUMS names, byte for byte, as served.
    static=$(in_main python -c 'from stocker.web.pages import STATIC_DIR; print(STATIC_DIR)')
    [ -n "$static" ] || fail "the image does not say where its static files are" || return 1
    for path in \
        vendor/echarts.custom.min.js vendor/htmx.min.js vendor/alpine.min.js \
        fonts/IBMPlexSans-Regular-Latin1.woff2 fonts/IBMPlexSans-Medium-Latin1.woff2 \
        fonts/IBMPlexSans-SemiBold-Latin1.woff2 \
        fonts/IBMPlexSansJP-Regular.woff2 fonts/IBMPlexSansJP-SemiBold.woff2; do
        code=$(status_of "/static/$path")
        [ "$code" = 200 ] || fail "/static/$path answered $code, not 200" || return 1
        name=${path##*/}
        sums=$(in_main cat "$static/${path%/*}/CHECKSUMS")
        wanted_sum=$(printf '%s\n' "$sums" | awk -v name="$name" '$2 == name {print $1}')
        served=$(curl --silent --noproxy '*' --max-time 30 "$BASE/static/$path" 2>>"$LOG" |
            docker exec -i "$MAIN" sha256sum 2>>"$LOG" | awk '{print $1}')
        [ -n "$wanted_sum" ] && [ "$served" = "$wanted_sum" ] ||
            fail "/static/$path is not the file its CHECKSUMS names" || return 1
    done
    in_main test -s /app/LICENSE || fail "/app/LICENSE is missing" || return 1
    in_main test -s /app/THIRD_PARTY_LICENSES || fail "/app/THIRD_PARTY_LICENSES is missing" || return 1
    in_main grep --quiet --fixed-strings 'IBM Plex Sans JP' /app/THIRD_PARTY_LICENSES ||
        fail "/app/THIRD_PARTY_LICENSES does not name IBM Plex Sans JP"
}

row_4() {
    need_main || return 1
    local found packages name
    # Folders of the checkout, in /app or beside the installed packages.
    found=$(in_main sh -c '
        for name in tests docs scripts .git; do
            for place in /app /app/.venv /app/.venv/lib/python*/site-packages \
                /app/.venv/lib/python*/site-packages/stocker; do
                [ -e "$place/$name" ] && echo "$place/$name"
            done
        done
        exit 0')
    [ -z "$found" ] || fail "the image holds $(echo $found)" || return 1
    # Programs that build or test it, anywhere in the image.
    found=$(in_main sh -c '
        find / -xdev \( -path /proc -o -path /sys \) -prune -o \
            \( -name .git -o -name uv -o -name uvx -o -name curl \
               -o -name "tailwindcss*" -o -name "playwright*" \) -print 2>/dev/null
        for name in uv uvx curl tailwindcss playwright git; do
            command -v "$name"
        done
        exit 0')
    [ -z "$found" ] || fail "the image holds $(echo $found)" || return 1
    # The virtualenv has no pip of its own: its packages are read by its own Python.
    packages=$(in_main /app/.venv/bin/python -c "import importlib.metadata as m; print('\n'.join(sorted(d.name.lower() for d in m.distributions())))" | tr '_' '-')
    printf '%s\n' "$packages" | grep --quiet --line-regexp stocker ||
        fail "the packages of the image could not be listed" || return 1
    for name in pytest ruff mypy playwright time-machine pytest-asyncio; do
        if printf '%s\n' "$packages" | grep --quiet --line-regexp -- "$name"; then
            fail "$name is installed in the image"
            return 1
        fi
    done
}

row_5() {
    need_compose || return 1
    wait_until 60 answers || fail "/healthz did not answer within 60 s" || return 1
    [ "$(compose port stocker 7865 2>>"$LOG")" = "127.0.0.1:$PORT" ] ||
        fail "the port is not published on 127.0.0.1:$PORT alone" || return 1
    sends_to_setup || fail "/ is not open before a password is set" || return 1

    # A password of this run, never printed, and never on a command line. The README's
    # command is `docker compose exec stocker stocker password hash`; with no terminal
    # here it is given -T, and reads the password from standard input.
    local plain hash code
    plain=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
    [ "${#plain}" -eq 32 ] || fail "no password could be made up" || return 1
    hash=$(printf '%s\n' "$plain" |
        (cd "$WORK/compose" && docker compose exec -T stocker stocker password hash) 2>>"$LOG" |
        head -n 1)
    case "$hash" in
        scrypt:16384:8:1:*) ;;
        *) fail "\`stocker password hash\` did not print a hash" || return 1 ;;
    esac
    case "$hash" in *'$'* | *' '*) fail "the hash has a \$ or a space in it" || return 1 ;; esac
    (umask 077 && printf 'STOCKER_PASSWORD_HASH=%s\n' "$hash" >"$WORK/compose/.env") ||
        fail ".env could not be written" || return 1
    cd "$WORK/compose" && quiet docker compose up -d || fail "it did not start with the hash" || return 1
    wait_until 60 answers || fail "/healthz is closed, or did not answer, once a password is set" || return 1
    # What stocker was given is the hash as it was printed: the compose file changed nothing.
    [ "$(in_compose printenv STOCKER_PASSWORD_HASH)" = "$hash" ] ||
        fail "the hash did not reach stocker as it was printed" || return 1
    code=$(status_of /)
    [ "$code" = 303 ] || fail "/ answered $code, not 303, with a password set" || return 1
    case "$(location_of /)" in
        "$BASE/login" | "$BASE/login?"*) ;;
        *) fail "/ does not send the browser to /login" || return 1 ;;
    esac
    # The password it was made from opens it, and another does not.
    code=$(printf 'wrong-%s' "$plain" | curl --silent --noproxy '*' --max-time 20 --output /dev/null \
        --write-out '%{http_code}' --data-urlencode 'password@-' "$BASE/login" 2>>"$LOG")
    [ "$code" = 401 ] || fail "a wrong password was answered $code, not 401" || return 1
    code=$(printf '%s' "$plain" | curl --silent --noproxy '*' --max-time 20 --output /dev/null \
        --write-out '%{http_code}' --cookie-jar "$WORK/compose/cookies" \
        --data-urlencode 'password@-' "$BASE/login" 2>>"$LOG")
    [ "$code" = 303 ] || fail "the password was answered $code, not 303" || return 1
    # Signed in, the first steps of this new stocker answer.
    code=$(curl --silent --noproxy '*' --max-time 10 --output /dev/null --write-out '%{http_code}' \
        --cookie "$WORK/compose/cookies" "$BASE/setup" 2>>"$LOG")
    rm -f "$WORK/compose/cookies"
    [ "$code" = 200 ] || fail "/setup answered $code, not 200, once signed in" || return 1

    # Open again, as row 8 needs it.
    rm -f "$WORK/compose/.env"
    cd "$WORK/compose" && quiet docker compose up -d || fail "it did not start again without the hash" || return 1
    wait_until 60 answers || fail "it did not answer once the hash was taken out" || return 1
    sends_to_setup || fail "/ stayed closed once the hash was taken out"
}

row_6() {
    make_volume "$OWNED_VOLUME" 99:100 || fail "the volume could not be made" || return 1
    MADE_CONTAINERS="$MADE_CONTAINERS $OWNED"
    quiet docker run -d --pull=never --name "$OWNED" --user 99:100 -e STOCKER_PROVIDER=fake \
        -v "$OWNED_VOLUME":/data:nocopy "$IMAGE" || fail "the container could not be started" || return 1
    wait_until 90 is_healthy "$OWNED" || fail "Docker did not call it healthy within 90 s" || return 1
    local mode
    mode=$(docker exec "$OWNED" stat -c '%a %u' /data/stocker.db 2>>"$LOG")
    [ "$mode" = "600 99" ] || fail "/data/stocker.db is \"$mode\", not mode 600 of user 99"
}

row_7() {
    make_volume "$CLOSED_VOLUME" 0:0 || fail "the volume could not be made" || return 1
    MADE_CONTAINERS="$MADE_CONTAINERS $CLOSED"
    quiet docker run -d --pull=never --name "$CLOSED" --user 99:100 -e STOCKER_PROVIDER=fake \
        -v "$CLOSED_VOLUME":/data:nocopy "$IMAGE" || fail "the container could not be started" || return 1
    wait_until 30 has_exited "$CLOSED" || fail "it had not exited after 30 s" || return 1
    local code said
    code=$(docker inspect --format '{{.State.ExitCode}}' "$CLOSED" 2>>"$LOG")
    [ -n "$code" ] && [ "$code" != 0 ] || fail "it exited with code \"$code\"" || return 1
    said=$(docker logs "$CLOSED" 2>&1)
    printf '%s\n' "$said" >>"$LOG"
    case "$said" in *Traceback*) fail "its log has a traceback" || return 1 ;; esac
    [ "$(printf '%s\n' "$said" | wc -l | tr -d ' ')" = 1 ] ||
        fail "its log is not one sentence" || return 1
    case "$said" in
        *"data folder /data:"*"user number 99,"*) ;;
        *) fail "its log does not name the folder and the user number" || return 1 ;;
    esac
    # Told to restart, as the README's commands tell it, it goes round and never looks well.
    MADE_CONTAINERS="$MADE_CONTAINERS $LOOPING"
    quiet docker run -d --pull=never --name "$LOOPING" --restart unless-stopped --user 99:100 \
        -e STOCKER_PROVIDER=fake -v "$CLOSED_VOLUME":/data:nocopy "$IMAGE" ||
        fail "the container could not be started with --restart" || return 1
    if wait_until 60 is_healthy "$LOOPING"; then
        fail "Docker called it healthy on a folder it cannot write in"
        return 1
    fi
    case "$(docker logs "$LOOPING" 2>&1)" in
        *Traceback*) fail "its log has a traceback when it restarts" || return 1 ;;
    esac
    quiet docker rm --force "$LOOPING"
}

# What the Holdings page says everything is worth, waited for: the price of a stock
# just bought is fetched after the trade is stored.
holdings_say() {
    wait_until 30 page_says /holdings "$1"
}

row_8() {
    need_compose || return 1
    wait_until 60 answers || fail "it did not answer" || return 1
    [ "$(status_of /holdings)" = 200 ] || fail "/holdings is not open" || return 1
    local day kept
    day=$(in_compose python -c 'import datetime; print(datetime.date.today() - datetime.timedelta(days=10))')
    case "$day" in
        [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
        *) fail "the day of the trade could not be worked out" || return 1 ;;
    esac
    quiet compose exec -T stocker stocker settings display-currency GBP ||
        fail "the display currency could not be set" || return 1
    quiet compose exec -T stocker stocker portfolio add Check ||
        fail "the portfolio could not be added" || return 1
    quiet compose exec -T stocker stocker trade add Check FAKE:DEMO.B buy "$day" 100 2 ||
        fail "the first trade could not be added" || return 1
    holdings_say '£250.00' || fail "/holdings does not say £250.00 for 100 DEMO.B" || return 1

    cd "$WORK/compose" || return 1
    quiet docker compose exec -T stocker stocker backup /data/stocker-backup.db ||
        fail "the backup could not be made" || return 1
    quiet compose exec -T stocker stocker trade add Check FAKE:DEMO.B buy "$day" 50 2 ||
        fail "the second trade could not be added" || return 1
    holdings_say '£375.00' || fail "/holdings does not say £375.00 for 150 DEMO.B" || return 1

    # While stocker runs, a restore is refused and changes nothing.
    if quiet compose exec -T stocker stocker restore /data/stocker-backup.db; then
        fail "a restore was let through while stocker was running"
        return 1
    fi
    kept=$(in_compose sh -c 'ls /data | grep -c before-restore')
    [ "$kept" = 0 ] || fail "the refused restore put the database aside" || return 1
    page_says /holdings '£375.00' || fail "the refused restore changed what is held" || return 1

    # The README's three commands.
    quiet docker compose stop stocker || fail "\`docker compose stop stocker\` failed" || return 1
    quiet docker compose run --rm stocker stocker restore /data/stocker-backup.db ||
        fail "the restore failed" || return 1
    quiet docker compose up -d || fail "it did not start after the restore" || return 1

    wait_until 60 answers || fail "it did not answer after the restore" || return 1
    holdings_say '£250.00' || fail "/holdings does not say £250.00 after the restore" || return 1
    if page_says /holdings '£375.00'; then
        fail "/holdings still says £375.00 after the restore"
        return 1
    fi
    kept=$(in_compose sh -c 'ls /data | grep -c "^stocker\.db\.before-restore-"')
    [ "$kept" = 1 ] || fail "the database that was replaced is not kept beside the new one" || return 1
    [ "$(in_compose stat -c '%a' /data/stocker.db)" = 600 ] ||
        fail "the restored database is not its owner's alone"
}

row_9() {
    if [ "$MAIN_STATE" = "" ]; then
        # Rows 5 and 8 were asked for without rows 1 to 4: Compose holds the port.
        stop_compose
        need_main || return 1
        wait_until 60 answers || fail "it did not answer" || return 1
    fi
    [ "$MAIN_STATE" != failed ] || fail "the container could not be started" || return 1
    stop_main
    [ -z "$STOP_SAID" ] || fail "$STOP_SAID"
}

row_10() {
    # Both platforms are built and kept nowhere: not loaded, not pushed.
    quiet docker buildx build --platform linux/amd64,linux/arm64 --output type=cacheonly "$ROOT" ||
        fail "the image does not build for linux/amd64 and linux/arm64" || return 1
    MADE_IMAGE="$OTHER_PLATFORM_IMAGE"
    quiet docker buildx build --platform linux/amd64 --load --tag "$OTHER_PLATFORM_IMAGE" "$ROOT" ||
        fail "the amd64 image could not be built and loaded" || return 1
    [ "$(docker image inspect --format '{{.Architecture}}' "$OTHER_PLATFORM_IMAGE" 2>>"$LOG")" = amd64 ] ||
        fail "the image loaded is not the amd64 one" || return 1
    # Row 1 on it, by this script, once the port is free.
    stop_main
    stop_compose
    DOCKER_CHECK_ROWS=1 quiet "$SELF" "$OTHER_PLATFORM_IMAGE" "$PORT" ||
        fail "the amd64 image did not pass row 1"
}

TITLES=(
    ""
    "the README's single-machine docker run answers on 127.0.0.1:$PORT and is healthy"
    "it runs as user 1000, not root, and its database is mode 600"
    "it serves the pages, the stylesheet, the scripts, all five fonts and the licences"
    "it holds no tests, docs, scripts, .git, uv, curl, tailwindcss, playwright or dev package"
    "the README's Compose commands bring it up, and a password hash in .env closes it"
    "--user 99:100 on a volume that user owns is healthy, its database mode 600"
    "--user 99:100 on a volume it cannot write exits with one sentence and is never healthy"
    "a backup at £250.00, £375.00 after, and £250.00 again by the README's restore"
    "docker stop ends it within 10 s with code 0 and no traceback"
    "it builds for linux/amd64 and linux/arm64, and the amd64 image passes row 1"
)

for row in 1 2 3 4 5 6 7 8 9 10; do
    wanted "$row" || continue
    WHY=""
    cd "$WORK" || exit 1
    if "row_$row"; then
        if [ "$row" = 9 ]; then
            echo "ok $row ${TITLES[$row]} (${STOP_TOOK:-0} s)"
        else
            echo "ok $row ${TITLES[$row]}"
        fi
    else
        FAILED=1
        echo "FAILED $row ${TITLES[$row]}: ${WHY:-it failed}"
        {
            echo "--- row $row: the last of what Docker said ---"
            tail -n 25 "$LOG"
        } >&2
    fi
    echo "=== end of row $row ===" >>"$LOG"
done

exit "$FAILED"
