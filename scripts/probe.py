"""Show which fields Contact Energy returns for your account.

Prints field names and types only, never values, so the output is safe to share.
Needs aiohttp:  python -m pip install aiohttp
"""

import asyncio
from datetime import date, timedelta
from getpass import getpass
import importlib.util
import json
from pathlib import Path
import sys

import aiohttp

COMPONENT = Path(__file__).parents[1] / "custom_components" / "contact_energy_nz"


def load(name):
    """Load a module without importing the package, which needs Home Assistant."""
    spec = importlib.util.spec_from_file_location(
        f"contact_{name}", COMPONENT / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def main():
    """Sign in, call each endpoint once and print what came back."""
    api, models = load("api"), load("models")
    email = input("Contact Energy email: ").strip()
    password = getpass("Password (not shown): ")
    today = date.today()
    async with aiohttp.ClientSession() as session:
        client = api.ContactEnergyClient(session, email, password)
        try:
            first = await client.async_get_account()
        except api.ContactEnergyError as err:
            sys.exit(f"Could not sign in: {err}")
        for account_id in models.account_ids(first):
            detail = first.get("accountDetail")
            if models.identifier(models.lookup(detail, "id")) != account_id:
                try:
                    answer = await client.async_get_account(account_id)
                except api.ContactEnergyError as err:
                    print(f"One account: {err}")
                    continue
                detail = answer.get("accountDetail")
            await client.async_get_plans(account_id)
            try:
                await client.async_get_bill(account_id)
            except api.ContactEnergyError as err:
                print(f"Bill: {err}")
            for interval, days in (("monthly", 100), ("daily", 10)):
                try:
                    await client.async_get_broadband(
                        account_id, interval, today - timedelta(days=days), today
                    )
                except api.ContactEnergyError as err:
                    print(f"Broadband: {err}")
            for contract in models.parse_contracts(account_id, detail):
                print(f"\nContract type: {contract.kind}")
                if not contract.is_energy:
                    continue
                for interval, start, end in (
                    ("hourly", today - timedelta(days=4), today - timedelta(days=4)),
                    ("daily", today - timedelta(days=10), today),
                    ("monthly", today - timedelta(days=100), today),
                ):
                    try:
                        rows = await client.async_get_usage(
                            account_id, contract.contract_id, interval, start, end
                        )
                        print(f"  {interval}: {len(rows)} records")
                    except api.ContactEnergyError as err:
                        print(f"  {interval}: {err}")
        print("\nFields returned (no values):")
        print(json.dumps(client.shapes, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
