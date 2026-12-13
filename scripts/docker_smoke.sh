#!/bin/bash
# Smoke-test a built trac-mcp-server image: start it, wait for /healthz,
# and check that the "release" it reports is the commit it was built from
# (Trac /trac_mcp_server #284). Usage:
#
#   docker build --build-arg RELEASE_SHA="$sha" -t trac-mcp-server:ci .
#   scripts/docker_smoke.sh trac-mcp-server:ci "$sha"
#
# Pass "unknown" as the sha to check an image built without the build arg.
# Needs no reachable Trac: the server runs in OIDC-only mode (a dummy
# TRAC_MCP_OIDC_RPC_URL), which skips the startup connection test that a
# username/password setup runs, and which is the one auth mode that is not
# a static TRAC_MCP_AUTH_TOKEN (the two are mutually exclusive). The
# container is removed on exit. HOST_PORT overrides the published port (default 8080).

set -u

if [ "$#" -ne 2 ]; then
    echo "usage: $0 IMAGE EXPECTED_RELEASE" >&2
    exit 2
fi
image=$1
expected=$2
port=${HOST_PORT:-8080}

cid=$(docker run -d \
    -e TRAC_URL=http://127.0.0.1:9/trac \
    -e TRAC_MCP_OIDC_RPC_URL=http://127.0.0.1:9/trac/oidc/rpc \
    -p "127.0.0.1:${port}:8080" \
    "$image") || exit 1
trap 'docker rm -f "$cid" >/dev/null 2>&1' EXIT

body=""
for _ in $(seq 60); do
    if body=$(curl -fsS "http://127.0.0.1:${port}/healthz" 2>/dev/null); then
        break
    fi
    body=""
    sleep 1
done
if [ -z "$body" ]; then
    echo "ERROR: /healthz did not answer within 60 s; container log:" >&2
    docker logs "$cid" >&2
    exit 1
fi

echo "healthz: $body"
got=$(printf '%s' "$body" | python3 -c 'import json, sys; print(json.load(sys.stdin).get("release"))')
if [ "$got" != "$expected" ]; then
    echo "ERROR: release is \"$got\", expected \"$expected\"" >&2
    exit 1
fi
echo "OK: release $got"
