"""A stand-in for Contact's API with made-up data."""

import asyncio
from datetime import date, datetime, timedelta
import json
from zoneinfo import ZoneInfo

NZ = ZoneInfo("Pacific/Auckland")
EMAIL = "person@example.invalid"
PASSWORD = "not-a-real-password"


class FakeResponse:
    contact = None

    def __init__(self, status, data):
        self.status, self._data = status, data

    async def __aenter__(self):
        if self.contact:
            self.contact.open += 1
            self.contact.most_open = max(self.contact.most_open, self.contact.open)
        # Lets other requests start, as waiting for a real answer would.
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *args):
        if self.contact:
            self.contact.open -= 1

    @property
    def content(self):
        return self

    async def iter_chunked(self, size):
        """Give the answer in pieces, as a real one would be."""
        body = self._data
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        for start in range(0, len(body), size):
            yield body[start : start + size]


class FakeContact:
    """Acts as an aiohttp session."""

    def __init__(self, email=EMAIL):
        self.email = email
        self.password = PASSWORD
        # A status or FakeResponse to answer with, or an error to raise, by how the path
        # starts
        self.broken = {}
        # How many requests are waiting for an answer now, and at the most
        self.open = self.most_open = 0
        self.published_to = datetime.now(NZ).date() - timedelta(days=2)
        self.logins = 0
        self.valid_token = None
        self.expired_status = 502
        self.rejected_keys = set()
        self.failing_days = set()
        self.calls = []
        self.on_usage = None
        self.account = ACCOUNT
        self.second_account_status = 200
        self.monthly_fails = False
        self.broadband_status = 200
        self.history_from = self.published_to - timedelta(days=95)
        # Whether a date range is answered in full or with only its first day
        self.ranges_work = True
        self.failing_before = None
        # The newest day with a cost, if costs are published later than usage
        self.costs_to = None
        # The first of a run of days that all have broadband usage
        self.broadband_from = None
        # Dates to give monthly and broadband usage for, whatever was asked for
        self.odd_dates = []

    def request(self, method, url, **kwargs):
        response = self._answer(method, url.split(".net", 1)[1], **kwargs)
        response.contact = self
        return response

    def _answer(self, method, path, *, headers, params=None, json=None, **kwargs):
        self.calls.append((method, path, params))
        if headers["x-api-key"] in self.rejected_keys:
            return FakeResponse(403, {"message": "Forbidden"})
        if path == "/login/v2":
            self.logins += 1
        for start, problem in self.broken.items():
            if path.startswith(start):
                if isinstance(problem, Exception):
                    raise problem
                if isinstance(problem, int):
                    return FakeResponse(problem, {})
                return problem
        if path == "/login/v2":
            if json != {"username": self.email, "password": self.password}:
                return FakeResponse(401, {})
            self.valid_token = f"token-{self.logins}"
            return FakeResponse(200, {"token": self.valid_token, "bp": "9990001"})
        if headers["session"] != self.valid_token:
            return FakeResponse(self.expired_status, {})
        if path == "/accounts/v2":
            if params.get("ba") == "600":
                return FakeResponse(self.second_account_status, SECOND_ACCOUNT)
            return FakeResponse(200, self.account)
        if path == "/usage/v2/plan-details":
            return FakeResponse(200, PLAN)
        if path == "/panel-plans/v2":
            return FakeResponse(200, {"premises": []})
        if path.startswith("/usage/v2/"):
            return self._usage(path.rsplit("/", 1)[1], params)
        if path == "/devoli/v2/bbusage":
            return FakeResponse(self.broadband_status, self._broadband(params))
        if path == "/interactive-bill":
            return FakeResponse(200, BILL)
        return FakeResponse(403, {})

    def _usage(self, contract, params):
        start = date.fromisoformat(params["from"])
        if self.on_usage:
            self.on_usage(contract, params["interval"], start)
        if params["interval"] == "monthly":
            if self.monthly_fails:
                return FakeResponse(502, {})
            return FakeResponse(
                200,
                [
                    _row(datetime(start.year, start.month, 1), 100),
                    _row(
                        datetime.now(NZ).replace(
                            day=1, hour=0, minute=0, second=0, microsecond=0
                        ),
                        50,
                    ),
                    *(_row(moment, 7) for moment in self.odd_dates),
                ],
            )
        end = date.fromisoformat(params["to"])
        days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
        if contract == "222" or self.failing_days.intersection(days):
            return FakeResponse(502, {})
        if self.failing_before and start < self.failing_before:
            return FakeResponse(502, {})
        rows = []
        for day in days if self.ranges_work else days[:1]:
            if self.history_from <= day <= self.published_to:
                midnight = datetime(day.year, day.month, day.day)
                for hour in range(24):
                    row = _row(midnight + timedelta(hours=hour), 1)
                    if self.costs_to and day > self.costs_to:
                        row["dollarValue"] = None
                    rows.append(row)
        return FakeResponse(200, rows)

    def _broadband(self, params):
        start, end = (date.fromisoformat(params[key]) for key in ("start", "end"))
        gaps = {"monthly": (60, 30, 0), "daily": (2, 1, 0)}[params["range"]]
        used = dict(zip(gaps, (100.5, 200.5, 50.5), strict=True))
        if self.broadband_from and params["range"] == "daily":
            first = max(start, self.broadband_from)
            used = dict.fromkeys(range((end - first).days + 1), 1)
        usage = [
            {"rangeStart": str(end - timedelta(days=gap)), "totalGigabytes": size}
            for gap, size in used.items()
        ]
        usage += [
            {"rangeStart": moment.isoformat(), "totalGigabytes": 7}
            for moment in self.odd_dates
        ]
        return {"services": [{"usage": usage}]}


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
        "payments": [
            {"amount": "$90.00", "date": "01 Nov 2026"},
            {"amount": "$1,120.50", "date": "01 Dec 2026"},
        ],
        "isDirectDebit": True,
        "accountBalance": {"currentBalance": "12.34"},
        "invoice": {"amountDue": 150.0, "paymentDueDate": "04 Dec 2026"},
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
                        "registers": [
                            {
                                "id": "1",
                                "registerType": "Anytime",
                                "readingUnit": "kWh",
                                "previousMeterReading": "12345",
                                "previousMeterReadingDate": "02 Jan 2027",
                            }
                        ],
                    }
                ],
            },
            {"id": "222", "contractType": 2, "icp": "ICP-GAS", "status": "Active"},
            {"id": "333", "contractType": 4, "product": {"name": "Broadband"}},
        ],
    },
}
PLAN = {
    "premises": [
        {
            "services": [
                {
                    "contract": {"contractId": "111"},
                    "planDetails": {
                        "externalPlanDescription": "Example Plan",
                        "benefitEndDate": "2027-06-30",
                        "earlyTerminationFeeAmount": "$150.00",
                    },
                },
                {
                    "serviceDescription": "Broadband",
                    "contract": {"contractId": "444"},
                    "planDetails": {"price": {"gstInclusiveMonthlyPrice": "$85.00"}},
                },
            ]
        }
    ]
}


def _charge(description, price, **extra):
    return {
        "Contract": "0111",
        "Description": description,
        "Price": price,
        "CurrencyType": "cents",
        **extra,
    }


# The kind of gaps and surprises other customers' accounts might have
SECOND_ACCOUNT = {
    "accountDetail": {
        "id": "600",
        "accountBalance": None,
        "invoice": [],
        "payments": "none",
        "contracts": [
            None,
            {"id": "666", "contractType": "new kind", "devices": "none"},
            {"id": "777", "type": "Gas", "devices": [{"registers": [None, {}]}]},
        ],
    }
}
BILL = {
    "CustomerName": "Secret Person",
    "TotalCurrentCharges": "210.50",
    "PrintDate": "2026-12-01T00:00:00",
    "StartBillingPeriod": "2026-11-01",
    "EndBillingPeriod": "2026-11-30",
    "VariableCharges": [
        _charge("Peak", "20.000", Consumption="500", AmountExclGST="100.00"),
        _charge("Night", "10.000"),
    ],
    "FixedCharges": [_charge("Daily", "100.0", Days="30", AmountExclGST="30.00")],
}
