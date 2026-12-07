"""Bootstrap and maintain local operator-console accounts and allowed senders."""
import argparse
import getpass

import workflow_store as store


def main():
    parser = argparse.ArgumentParser(description="Location Automate workflow administration")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-account", help="Create an admin or operator dashboard login")
    create.add_argument("username")
    create.add_argument("--role", choices=["admin", "operator"], default="admin")
    add = sub.add_parser("allowlist-add", help="Add or re-enable an incoming SMS requester")
    add.add_argument("phone")
    add.add_argument("--label", default="")
    add.add_argument("--note", default="")
    disable = sub.add_parser("allowlist-disable", help="Disable an incoming SMS requester")
    disable.add_argument("phone")
    args = parser.parse_args()

    store.init_db()
    if args.command == "create-account":
        password = getpass.getpass("Password (minimum 12 characters): ")
        confirmation = getpass.getpass("Confirm password: ")
        if password != confirmation:
            parser.error("Passwords do not match")
        store.create_account(args.username, password, args.role)
        print(f"Created {args.role} account {args.username!r}.")
    elif args.command == "allowlist-add":
        phone = store.add_allowed_sender(args.phone, args.label, args.note, "cli")
        print(f"Allowed requester {phone}.")
    elif args.command == "allowlist-disable":
        if store.set_allowed_sender_active(args.phone, False, "cli"):
            print(f"Disabled requester {args.phone}.")
        else:
            parser.error("Number was not found in the allowlist")


if __name__ == "__main__":
    main()
