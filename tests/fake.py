"""A stand-in for Contact's API with made-up data."""

from datetime import date, datetime, timedelta
import json
from zoneinfo import ZoneInfo

NZ = ZoneInfo("Pacific/Auckland")
EMAIL = "person@example.invalid"
PASSWORD = "not-a-real-password"


class FakeResponse:
    def __init__(self, status, data):
        self.status, self._data = status, data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def json(self, content_type=None):
        return json.loads(json.dumps(self._data))


class FakeContact:
    """Acts as an aiohttp session."""

    def __init__(self):
        self.password = PASSWORD
        self.published_to = datetime.now(NZ).date() - timedelta(days=2)
        self.logins = 0
        self.valid_token = None
        self.expired_status = 502
        self.rejected_keys = set()
        self.failing_days = set()
        self.calls = []
        self.on_usage = None

    def request(self, method, url, *, headers, params=None, json=None, **kwargs):
        path = url.split(".net", 1)[1]
        self.calls.append((method, path, params))
        if headers["x-api-key"] in self.rejected_keys:
            return FakeResponse(403, {"message": "Forbidden"})
        if path == "/login/v2":
            self.logins += 1
            if json != {"username": EMAIL, "password": self.password}:
                return FakeResponse(401, {})
            self.valid_token = f"token-{self.logins}"
            return FakeResponse(200, {"token": self.valid_token, "bp": "9990001"})
        if headers["session"] != self.valid_token:
            return FakeResponse(self.expired_status, {})
        if path == "/accounts/v2":
            return FakeResponse(200, ACCOUNT)
        if path == "/usage/v2/plan-details":
            return FakeResponse(200, PLAN)
        if path.startswith("/usage/v2/"):
            return self._usage(path.rsplit("/", 1)[1], params)
        if path == "/interactive-bill":
            return FakeResponse(
                200, {"CustomerName": "Secret Person", "TotalAmount": 1}
            )
        return FakeResponse(403, {})

    def _usage(self, contract, params):
        start = date.fromisoformat(params["from"])
        if self.on_usage:
            self.on_usage(contract, params["interval"], start)
        if params["interval"] == "monthly":
            return FakeResponse(
                200,
                [
                    _row(datetime(start.year, start.month, 1), 100),
                    _row(
                        datetime.now().replace(
                            day=1, hour=0, minute=0, second=0, microsecond=0
                        ),
                        50,
                    ),
                ],
            )
        if contract == "222" or start in self.failing_days:
            return FakeResponse(502, {})
        if start > self.published_to:
            return FakeResponse(200, [])
        midnight = datetime(start.year, start.month, start.day)
        return FakeResponse(
            200, [_row(midnight + timedelta(hours=h), 1) for h in range(24)]
        )


def _row(start, value):
    start = start.replace(tzinfo=NZ)
    return {
        "currency": "NZD",
        "date": start.isoformat(timespec="milliseconds"),
        "value": f"{value:.3f}",
        "dollarValue": f"{value * 0.25:.3f}",
        "offpeakValue": "0.00",
        "offpeakDollarValue": "0.000",
        "unchargedValue": "0.00",
        "unit": "kWh",
        "timeZone": "Pacific/Auckland",
    }


ACCOUNT = {
    "accountsSummary": [{"id": "500", "nickname": "Example Street"}],
    "accountDetail": {
        "id": "500",
        "nickname": "Example Street",
        "paymentMethod": "Direct Debit",
        "isDirectDebit": True,
        "accountBalance": {"currentBalance": "12.34"},
        "invoice": {"amountDue": 356.06, "paymentDueDate": "04 Dec 2026"},
        "nextBill": {"date": "19 Jan 2027"},
        "contracts": [
            {
                "id": "111",
                "contractType": 1,
                "icp": "ICP-EXAMPLE",
                "status": "Active",
                "devices": [
                    {
                        "nextMeterReadDate": "02 Feb 2027",
                        "registers": [{"previousMeterReadingDate": "02 Jan 2027"}],
                    }
                ],
            },
            {"id": "222", "contractType": 2, "icp": "ICP-GAS", "status": "Active"},
            {"id": "333", "contractType": 3, "product": {"name": "Broadband"}},
        ],
    },
}
PLAN = {
    "premises": [
        {
            "services": [
                {
                    "contract": {"contractId": "111"},
                    "planDetails": {"externalPlanDescription": "Example Plan"},
                }
            ]
        }
    ]
}
