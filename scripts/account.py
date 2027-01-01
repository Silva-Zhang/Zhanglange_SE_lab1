"""Provision trusted roles from the local terminal only."""

import argparse
from getpass import getpass

from encore.accounts import Credentials, create_user
from encore.main import DEFAULT_PATH, Database


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["viewer", "checker", "organizer", "admin"])
    parser.add_argument("name")
    args = parser.parse_args()
    password = getpass("Password (8-128 characters): ")
    data = Credentials(name=args.name, password=password)
    print(create_user(Database(DEFAULT_PATH), data, args.role))


if __name__ == "__main__":
    main()
