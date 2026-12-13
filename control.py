import os
import sys
import argparse
from typing import Optional, Sequence
from crm_engine import CRMEngine


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Authenticated Multi-Channel Acquisition Command Control")
    parser.add_argument(
        "command",
        nargs="?",
        default="",
        help="Command string (e.g., 'STATUS', 'PAUSE ACQUISITION', 'SET DAILY LIMIT 10')",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Authentication token matching COMMAND_AUTH_TOKEN",
    )
    parser.add_argument(
        "--authorize",
        action="store_true",
        help="Explicit authorization flag required to resume after 40-client pause or 50-client hard stop",
    )
    parser.add_argument("--confirm-domain", default="", help="Domain to confirm as a paying client")
    parser.add_argument("--confirm-name", default="", help="Firm name for confirmed paying client")
    parser.add_argument("--confirm-ref", default="", help="Invoice/Contract reference for paying client")
    parser.add_argument("--mrr", type=float, default=0.0, help="Monthly Recurring Revenue (USD) for confirmed client")
    parser.add_argument("--opt-out", default="", help="Email or domain to add to permanent opt-out list")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    crm = CRMEngine()

    if args.confirm_domain:
        ok, msg, _ = crm.confirm_paying_client(
            args.confirm_domain,
            args.confirm_name,
            args.confirm_ref,
            monthly_revenue=args.mrr,
        )
        print(msg)
        if ok:
            crm.export_dashboard(run_summary={"Command": "CONFIRM_CLIENT", "Result": msg})
        return 0 if ok else 1

    if args.opt_out:
        crm.record_opt_out(args.opt_out, reason="Manual CLI opt-out")
        crm.export_dashboard(run_summary={"Command": "OPT_OUT", "Status": "Recorded"})
        print(f"Opt-out recorded for: {args.opt_out}")
        return 0

    if not args.command.strip():
        parser.print_help()
        return 2

    token = args.token if args.token is not None else os.environ.get("COMMAND_AUTH_TOKEN", "")
    ok, message = crm.execute_command(args.command, token, explicit_authorization=args.authorize)
    print(message)
    if ok:
        crm.export_dashboard(run_summary={"Command": args.command.strip().upper(), "Result": message})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
