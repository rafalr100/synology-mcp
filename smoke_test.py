#!/usr/bin/env python3
"""Quick connectivity test for a configured NAS, without printing credentials.

Usage:
    python smoke_test.py [nas_id]
"""

import argparse
import asyncio

from synology_mcp import api, devices


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("nas_id", nargs="?", help="NAS identifier from list_nas")
    args = parser.parse_args()
    dev = devices.select_device(args.nas_id) if args.nas_id else devices.get_active_device()
    target = dev.quickconnect_id or dev.url
    print(f"Connecting to '{dev.id}' ({target}) as '{dev.user}' ...")
    await api._ensure_session(dev)
    print("Logged in.\n")

    info = await api.call("SYNO.DSM.Info", "getinfo", version=2)
    data = info.get("data", {})
    print(f"  Model:       {data.get('model')}")
    print(f"  DSM version: {data.get('version_string')}")
    print(f"  Temperature: {data.get('temperature')} C\n")

    shares = await api.call("SYNO.FileStation.List", "list_share", version=2)
    names = [share["name"] for share in shares.get("data", {}).get("shares", [])]
    print(f"  Shares: {', '.join(names) if names else '(none / no permission)'}")

    await api.close()
    print("\nSmoke test passed.")


if __name__ == "__main__":
    asyncio.run(main())
