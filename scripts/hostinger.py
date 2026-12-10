#!/usr/bin/env python3
"""Minimal Hostinger API helper for DNS and nameserver work.

Auth: set HOSTINGER_API_TOKEN, or put the token in ~/.config/hostinger/token.
Create a token at https://hpanel.hostinger.com/profile/api.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import hostinger_api
from hostinger_api.exceptions import ApiException
from hostinger_api.models.domains_v1_portfolio_update_nameservers_request import (
    DomainsV1PortfolioUpdateNameserversRequest,
)

TOKEN_FILE = Path.home() / ".config" / "hostinger" / "token"


def get_token() -> str:
    token = os.environ.get("HOSTINGER_API_TOKEN")
    if not token and TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text().strip()
    if not token:
        sys.exit(
            "No API token. Set HOSTINGER_API_TOKEN or write it to "
            f"{TOKEN_FILE} (chmod 600)."
        )
    return token


def dump(obj) -> None:
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(mode="json")
    if isinstance(obj, list):
        obj = [o.model_dump(mode="json") if hasattr(o, "model_dump") else o for o in obj]
    print(json.dumps(obj, indent=2, default=str))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("domains", help="List domains in the account")

    p_dns = sub.add_parser("dns", help="List DNS records for a domain")
    p_dns.add_argument("domain")

    p_ns = sub.add_parser("ns", help="Show nameservers for a domain")
    p_ns.add_argument("domain")

    p_set = sub.add_parser("setns", help="Update nameservers for a domain")
    p_set.add_argument("domain")
    p_set.add_argument("nameservers", nargs="+", help="2-4 nameservers")
    p_set.add_argument("--yes", action="store_true", help="Skip confirmation")

    args = parser.parse_args()

    config = hostinger_api.Configuration(access_token=get_token())
    try:
        with hostinger_api.ApiClient(config) as api:
            if args.cmd == "domains":
                dump(hostinger_api.DomainsPortfolioApi(api).get_domain_list_v1())
            elif args.cmd == "dns":
                dump(hostinger_api.DNSZoneApi(api).get_dns_records_v1(args.domain))
            elif args.cmd == "ns":
                api_obj = hostinger_api.DomainsPortfolioApi(api)
                response = api_obj.get_domain_details_v1_without_preload_content(
                    args.domain
                )
                details = json.loads(response.data)
                dump(
                    {
                        "domain": details.get("domain"),
                        "status": details.get("status"),
                        "name_servers": details.get("name_servers"),
                    }
                )
            elif args.cmd == "setns":
                ns = args.nameservers
                if not 2 <= len(ns) <= 4:
                    sys.exit("Provide 2-4 nameservers.")
                if not args.yes:
                    answer = input(
                        f"Point {args.domain} to {', '.join(ns)}? [y/N] "
                    ).strip().lower()
                    if answer != "y":
                        sys.exit("Aborted.")
                request = DomainsV1PortfolioUpdateNameserversRequest(
                    ns1=ns[0],
                    ns2=ns[1],
                    ns3=ns[2] if len(ns) > 2 else None,
                    ns4=ns[3] if len(ns) > 3 else None,
                )
                dump(
                    hostinger_api.DomainsPortfolioApi(api).update_domain_nameservers_v1(
                        args.domain, request
                    )
                )
    except ApiException as exc:
        print(f"Hostinger API error {exc.status}: {exc.reason}", file=sys.stderr)
        if exc.body:
            print(exc.body, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
