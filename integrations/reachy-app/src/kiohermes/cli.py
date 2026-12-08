"""Fast local CLI: JSON in/out, no audio imports until explicit runtime activation."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from .config import Config
from .install import ActivationError
from .runtime import VERSION, ControlError, request, serve


def parser() -> argparse.ArgumentParser:
    """Build the local control CLI, without executing any operation."""
    p = argparse.ArgumentParser(
        prog="kiohermes", description="Local Reachy control, native Hermes sessions and optional OpenAI Realtime"
    )
    p.add_argument("--config", type=Path)
    p.add_argument("--state-dir", type=Path)
    p.add_argument("--json", action="store_true", help="JSON output (the default)")
    commands = p.add_subparsers(dest="command", required=True)
    for name in ["serve", "status", "devices", "on", "off", "version"]:
        commands.add_parser(name)
    install = commands.add_parser("install-autostart")
    install.add_argument("--python", type=Path, default=Path(sys.executable))
    install.add_argument("--replace", action="store_true")
    install.add_argument("--activate", action="store_true")
    install.add_argument("--robot-python", type=Path)
    install.add_argument("--serial")
    session = commands.add_parser("session").add_subparsers(dest="operation", required=True)
    session.add_parser("current")
    session.add_parser("list")
    session.add_parser("models")
    bind = session.add_parser("bind")
    bind.add_argument("session_id")
    new = session.add_parser("new")
    new.add_argument("--provider")
    new.add_argument("--model")
    new.add_argument("--cwd", type=Path)
    new.add_argument("--request-id")
    submit = commands.add_parser("submit")
    submit.add_argument("text", nargs="*")
    source = submit.add_mutually_exclusive_group()
    source.add_argument("--file", type=Path)
    source.add_argument("--stdin", action="store_true")
    submit.add_argument("--submission-id")
    submit.add_argument("--wait", action="store_true")
    head = commands.add_parser("head").add_subparsers(dest="operation", required=True)
    nudge = head.add_parser("nudge")
    nudge.add_argument("--yaw-degrees", type=float, required=True)
    return p


async def dispatch(args: argparse.Namespace) -> Any:
    """Execute one parsed request through the private runtime socket."""
    if args.command == "version":
        return {"version": VERSION}
    if args.command == "install-autostart":
        from .install import install

        return await asyncio.to_thread(
            install,
            args.python,
            replace=args.replace,
            activate=args.activate,
            robot_python=args.robot_python,
            serial=args.serial,
        )
    config = Config.load(args.config, args.state_dir)
    if args.command == "serve":
        await serve(config)
        return None
    method = args.command
    params = {}
    if method == "session":
        method = "session." + args.operation
        if args.operation == "bind":
            params = {"session_id": args.session_id}
        if args.operation == "new":
            params = {
                key: getattr(args, key) for key in ["provider", "model", "request_id"] if getattr(args, key) is not None
            }
            if args.cwd is not None:
                params["cwd"] = str(args.cwd)
    elif method == "submit":
        if args.file is not None:
            if args.file.stat().st_size > 128000:
                raise ControlError("task_file_too_large")
            text = args.file.read_text()
        elif args.stdin:
            text = sys.stdin.read(32001)
        else:
            text = " ".join(args.text)
        params = {"text": text, "wait": args.wait}
        if args.submission_id:
            params["submission_id"] = args.submission_id
    elif method == "head":
        method = "head.nudge"
        params = {"yaw_degrees": args.yaw_degrees}
    return await request(config.socket_path, method, params)


def main(argv: list[str] | None = None) -> int:
    """Print JSON results and return a sanitized process exit status."""
    args = parser().parse_args(argv)
    try:
        value = asyncio.run(dispatch(args))
        if value is not None:
            print(json.dumps(value, ensure_ascii=False, indent=2))
        return 0
    except (FileNotFoundError, ConnectionRefusedError):
        print(
            json.dumps(
                {"error": "runtime_not_running", "hint": "Start kiohermes serve or the installed desktop runtime."}
            ),
            file=sys.stderr,
        )
        return 2
    except ActivationError as error:
        print(
            json.dumps({"error": "autostart_activation_failed", "activated": False, "hint": str(error)}),
            file=sys.stderr,
        )
        return 5
    except ControlError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(json.dumps({"error": "operation_failed", "error_type": type(error).__name__}), file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
