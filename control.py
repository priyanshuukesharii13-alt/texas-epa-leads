import os
import sys
import argparse
from crm_engine import CRMEngine


def main():
    parser = argparse.ArgumentParser(description="Authenticated Multi-Channel Acquisition Command Control")
    parser.add_argument("command", help="Command string (e.g., 'STATUS', 'PAUSE ACQUISITION', 'SET DAILY LIMIT 10')")
    parser.add_argument(
        "--token",
        default=os.environ.get("COMMAND_AUTH_TOKEN", ""),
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
    parser.add_argument("--opt-out", default="", help="Email or domain to add to permanent opt-out list")

    args = parser.parse_args()
    crm = CRMEngine()

    if args.confirm_domain:
        ok, msg, _ = crm.confirm_paying_client(args.confirm_domain, args.confirm_name, args.confirm_ref)
        print(msg)
        sys.exit(0 if ok else 1)

    if args.opt_out:
        crm.record_opt_out(args.opt_out, reason="Manual CLI opt-out")
        print(f"Opt-out recorded for: {args.opt_out}")
        sys.exit(0)

    ok, message = crm.execute_command(args.command, args.token, explicit_authorization=args.authorize)
    print(message)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
