#!/bin/bash
# Runs one container job, as root in a Linux made for this job only. That Linux and
# everything in it is deleted afterwards (docs/gpu-runner.md, fleet_gpu_linux.py).
# The job itself only ever runs in a container. /job/env says what to run.
set -uo pipefail
. /job/env
say() { printf 'fleet: %s\n' "$*"; }
fail() { say "$*"; exit 1; }
export GIT_TERMINAL_PROMPT=0 GIT_ALLOW_PROTOCOL=https
mkdir -p /job/work /job/scratch /job/out

dockerd >/job/dockerd.log 2>&1 &
for _ in $(seq 120); do docker info >/dev/null 2>&1 && break; sleep 0.5; done
docker info >/dev/null 2>&1 || { tail -n 20 /job/dockerd.log; fail "docker did not start"; }

cd /job/work || exit 1
if [ -d /job/src ]; then
    say "the code sent with the job, commit $JOB_COMMIT"
    git -c init.defaultBranch=job init -q . &&
        GIT_ALLOW_PROTOCOL=file git fetch -q --depth 1 /job/src job &&
        [ "$(git rev-parse FETCH_HEAD)" = "$JOB_COMMIT" ] &&
        git -c advice.detachedHead=false checkout -q FETCH_HEAD ||
        fail "the code that was sent is not that commit"
    rm -rf /job/src
elif [ -n "$JOB_REPO" ]; then
    say "repo $JOB_REPO at $JOB_COMMIT"
    git -c init.defaultBranch=job init -q . &&
        git fetch -q --depth 1 "$JOB_REPO" "$JOB_COMMIT" &&
        git -c advice.detachedHead=false checkout -q FETCH_HEAD ||
        fail "could not get that commit"
fi
if [ -n "$JOB_COMMIT" ]; then
    [ -z "$JOB_REPO" ] || git remote add origin "$JOB_REPO"
    git submodule -q update --init --recursive --depth 1 ||
        fail "could not get the submodules; they come from their own servers and must be public"
fi
if [ -n "$JOB_DOCKERFILE" ]; then
    image=fleet-job
    say "building $JOB_DOCKERFILE"
    docker build --progress plain -t "$image" -f "$JOB_DOCKERFILE" . 2>&1 || fail "could not build the image"
else
    image="$JOB_IMAGE"
    say "pulling $image"
    docker pull -q "$image" 2>&1 || fail "could not pull the image"
fi

# /work is the repo, /scratch is an empty folder on the plain disk.
args=(--name job --init --gpus all --workdir /work --entrypoint sh
      --shm-size "$(($(awk '/^MemTotal/ {print $2}' /proc/meminfo) / 2))k"
      -v /job/work:/work -v /job/scratch:/scratch)
if [ "$JOB_PRIVILEGED" = 1 ]; then
    say "this job was allowed a privileged container"
    # Where a container inside this one finds the driver, which "--gpus" cannot nest.
    args+=(--privileged -v /usr/lib/wsl:/gpu-driver:ro)
else
    args+=(--security-opt no-new-privileges)
fi
chmod -R a+rwX /job/work /job/scratch   # the image may not run as root
docker create "${args[@]}" "$image" -c "$JOB_RUN" >/dev/null || fail "could not create the container"
say "running, $JOB_MODE"
timeout --foreground "$JOB_LIMIT" docker start --attach job 2>&1
if [ $? -eq 124 ]; then
    docker kill job >/dev/null 2>&1
    say "stopped after $JOB_LIMIT s"
    code=124
else
    code="$(docker inspect -f '{{.State.ExitCode}}' job)" || code=1
    [ "$(docker inspect -f '{{.State.OOMKilled}}' job)" = true ] && say "it ran out of memory"
fi

while IFS= read -r file; do
    [ -n "$file" ] || continue
    case "$file" in /*) from="$file" ;; *) from="/work/$file" ;; esac
    to="/job/out/${file#/}"
    mkdir -p "$(dirname "$to")"
    docker cp -q "job:$from" "$to" 2>/dev/null || say "no such file: $file"
done <<< "$JOB_FILES"
say "exit code $code"
# These two mean "the machine went away" to the caller.
case "$code" in 255 | 75) code=1 ;; esac
exit "$code"
