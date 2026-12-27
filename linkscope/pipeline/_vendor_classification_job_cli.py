"""Bounded local JSON protocol for an asynchronous host classification driver."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from linkscope.pipeline import _vendor_classification_jobs as jobs

MAX_REQUEST_BYTES = 64 * 1024
COMMANDS = {
    "snapshot": jobs.snapshot, "capability": jobs.capability, "claim": jobs.claim,
    "check": jobs.check,
    "started": jobs.started, "ended": jobs.ended, "complete": jobs.complete,
    "fail": jobs.fail, "invalidate": jobs.invalidate, "metric": jobs.metric,
    "assemble": jobs.assemble,
    "bind_native_task": jobs.bind_native_task, "renew_native_task": jobs.renew_native_task,
    "native_task_terminal": jobs.native_task_terminal,
    "bind_os_process": jobs.bind_os_process, "renew_os_process": jobs.renew_os_process,
    "os_process_exit": jobs.os_process_exit, "retire_os_process_result": jobs.retire_os_process_result,
    "extend_provider_allowance": jobs.extend_provider_allowance,
}


def _request(payload: bytes):
    jobs._require(len(payload) <= MAX_REQUEST_BYTES, "request_limit")
    result = jobs.decode(payload)
    jobs._require(type(result) is dict, "invalid_request")
    return result


def dispatch(queue: Path, command: str, request):
    jobs._require(type(command) is str and command in COMMANDS, "unknown_command")
    jobs._require(type(request) is dict, "invalid_request")
    return COMMANDS[command](queue, **request)


def serve(queue: Path) -> int:
    """Keep imports warm while a host consumes collection arrivals concurrently."""
    while True:
        line = sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 2)
        if not line:
            return 0
        identity = None
        try:
            jobs._require(len(line) <= MAX_REQUEST_BYTES and line.endswith(b"\n"), "request_limit")
            envelope = _request(line)
            jobs._require(set(envelope) == {"id", "command", "request"}, "invalid_request")
            identity = envelope["id"]
            jobs._require(type(identity) in (str, int) and len(str(identity)) <= 128, "invalid_request")
            result = {"id": identity, "result": dispatch(queue, envelope["command"], envelope["request"])}
        except jobs.JobProtocolError as exc:
            result = {"id": identity, "error": str(exc)}
        except Exception:
            result = {"id": identity, "error": "job_protocol_failed"}
        sys.stdout.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n")
        sys.stdout.flush()
        # A long line cannot be safely resynchronized without unbounded input.
        if len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
            return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=(*COMMANDS, "serve"))
    parser.add_argument("--queue", type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--request", type=Path)
    group.add_argument("--json")
    args = parser.parse_args(argv)
    if args.command == "serve":
        return serve(args.queue)
    try:
        payload = (jobs._read(args.request, MAX_REQUEST_BYTES) if args.request is not None
                   else (args.json or "{}").encode("utf-8"))
        result = dispatch(args.queue, args.command, _request(payload))
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except jobs.JobProtocolError as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    except Exception:
        print(json.dumps({"error": "job_protocol_failed"}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
