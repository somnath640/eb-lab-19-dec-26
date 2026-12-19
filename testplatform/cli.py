"""Admin CLI (deliberately NOT exposed over MCP): python -m testplatform.cli <cmd>"""
import argparse

from .core import Platform, ROLES


def main():
    ap = argparse.ArgumentParser(prog="testplatform")
    ap.add_argument("--db", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    t = sub.add_parser("add-tenant"); t.add_argument("id"); t.add_argument("name")
    a = sub.add_parser("add-actor"); a.add_argument("id"); a.add_argument("tenant"); a.add_argument("role", choices=sorted(ROLES))
    e = sub.add_parser("add-env"); e.add_argument("tenant"); e.add_argument("name")
    args = ap.parse_args()
    p = Platform(args.db)
    if args.cmd == "add-tenant": p.create_tenant(args.id, args.name)
    elif args.cmd == "add-actor": p.add_actor(args.id, args.tenant, args.role)
    elif args.cmd == "add-env": p.add_environment(args.tenant, args.name)
    print("ok")


if __name__ == "__main__":
    main()
