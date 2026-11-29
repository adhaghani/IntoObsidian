#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if ! command -v cygpath >/dev/null || [[ -z ${LOCALAPPDATA:-} ]]; then
    echo 'Run this script from Git Bash on Windows.' >&2
    exit 1
fi

hermes_dir="$(cygpath -u "$LOCALAPPDATA")/hermes"
llama_server="$hermes_dir/runtimes/llamacpp-external/b12065/llama-server.exe"
generation_model='LFM2.5-8B-A1B-Hermes-Agentic-Coder-Abliterated-v3-Q5_K_M'
embedding_model='all-MiniLM-L6-v2-ggml-model-f16'
log_dir='.intoobsidian'
server_pids=()

for path in "$llama_server" "$hermes_dir/models/$generation_model.gguf" "$hermes_dir/models/$embedding_model.gguf" intoobsidian.local.json; do
    if [[ ! -f $path ]]; then
        printf 'Required file missing: %s\n' "$path" >&2
        exit 1
    fi
done
command -v python >/dev/null || { echo 'Python is required on PATH.' >&2; exit 1; }
command -v curl >/dev/null || { echo 'curl is required on PATH.' >&2; exit 1; }

python - <<'PY'
import socket
import sys

for port in (8765, 8766, 8777):
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind(('127.0.0.1', port))
        except OSError as exc:
            sys.exit(f'Cannot use port {port}: {exc}. Stop the previous instance before starting this one.')
PY

mkdir -p -- "$log_dir"

cleanup() {
    for pid in "${server_pids[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
    for pid in "${server_pids[@]}"; do
        wait "$pid" 2>/dev/null || true
    done
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

start_model() {
    local port=$1 model=$2 alias=$3
    shift 3
    local log="$log_dir/llama-$port.log" health pid deadline
    printf 'Loading %s on CUDA0 (port %s)...\n' "$alias" "$port"
    "$llama_server" -m "$(cygpath -w "$hermes_dir/models/$model.gguf")" \
        --alias "$alias" --host 127.0.0.1 --port "$port" \
        --device CUDA0 -ngl all --fit off -np 1 -lv 4 "$@" >"$log" 2>&1 &
    pid=$!
    server_pids+=("$pid")
    deadline=$((SECONDS + 180))

    while kill -0 "$pid" 2>/dev/null && ((SECONDS < deadline)); do
        if health=$(curl --noproxy '*' -fs --max-time 2 "http://127.0.0.1:$port/health") &&
            [[ $health =~ \"status\"[[:space:]]*:[[:space:]]*\"ok\" ]]; then
            return 0
        fi
        sleep 1
    done

    printf 'Model server on port %s failed to start. See %s\n' "$port" "$log" >&2
    tail -n 25 -- "$log" >&2
    return 1
}

start_model 8777 "$generation_model" "$generation_model" \
    -c 8192 -fa on -ctk q8_0 -ctv q8_0 -b 256 -ub 128 --reasoning-budget 0
start_model 8766 "$embedding_model" intoobsidian-embed \
    -c 512 -b 512 -ub 512 --embeddings --pooling mean

python run.py
