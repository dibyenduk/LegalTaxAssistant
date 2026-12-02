"""Compatibility entry point for the explicit, file-driven user seeder."""

from mcp_server.seed_users import main


if __name__ == "__main__":
    raise SystemExit(main())
