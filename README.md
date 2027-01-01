# Contact Energy NZ for Home Assistant

Shows your Contact Energy (New Zealand) usage, costs and billing details in Home Assistant, including hourly history in the Energy dashboard.

> [!WARNING]
> This is an early version. It is unofficial, not affiliated with Contact Energy, and relies on the undocumented API behind Contact's website, which can change or stop working without notice. Check Contact's terms to decide whether you're comfortable using it.

## Install

You need [HACS](https://hacs.xyz) and Home Assistant 2026.8 or newer.

1. In HACS, open the menu (⋮) and choose **Custom repositories**.
2. Add `https://github.com/impulsenz/ha-contact-energy-nz` with the type **Integration**.
3. Download **Contact Energy NZ**, then restart Home Assistant.
4. Go to **Settings → Devices & services → Add integration**, choose **Contact Energy NZ** and sign in with your Contact Energy email address and password.

Recent usage appears within a minute or so. The 90 days of history for the Energy dashboard are fetched one day at a time and saved at the end, which takes about 5 minutes, so avoid restarting Home Assistant until then.

## Energy dashboard

Go to **Settings → Dashboards → Energy → Add consumption**. Pick the statistic named **Contact Energy _number_ consumption**. To include costs, choose **Use an entity tracking the total costs** and pick the matching **cost** statistic.

## What you get

What appears depends on what Contact returns for your account.

| Group | Values |
| --- | --- |
| Hourly history (electricity) | Usage, cost, off-peak usage and cost, free usage |
| Usage sensors | Latest day: usage, cost, off-peak and free. This month and last month: usage and cost |
| Rates | Price per kWh and per day for each charge on your latest bill, including GST |
| Billing | Balance, amount due and due date, last payment, latest bill and its period, next bill date and amount |
| Service | Plan name, dates and early termination fee, last meter reading, meter reading dates, ICP number (off by default) |
| Account settings | Payment method, billing frequency, direct debit, SmoothPay, prepay |

## Limits

- **It isn't live.** Contact publishes usage a day or more late. The integration checks every 6 hours. For live power you need a hardware monitor.
- **Gas has monthly figures only**, as sensors rather than Energy dashboard history.
- **Rates come from your latest bill**, so they lag a price change until the next bill. They're left out if the bill's figures don't add up clearly.
- Your name, address and any medical or vulnerability flags on the account are never shown as sensors.
- Off-peak and free figures are Contact's own `offpeakValue` and `unchargedValue` fields, whose exact meaning may vary by plan.

## Your login

- Your password is sent only to Contact Energy, over HTTPS. There is no other server and no tracking.
- Contact has no app passwords or third-party sign-in, and its sessions are short, so Home Assistant has to keep your password. It is stored **unencrypted** in Home Assistant's own configuration, like other integrations' passwords. Anyone with access to your Home Assistant files or unencrypted backups could read it, so use a password you don't use elsewhere.
- If Contact refuses the password, the integration stops and asks you to sign in again rather than retrying, to avoid locking your account.

## Help improve it

Accounts and plans differ, and this has only been tried on a few. Gas, prepay and solar accounts especially need checking. To show what Contact returns for yours, open the integration's menu (⋮), choose **Download diagnostics** and attach the file to an [issue](https://github.com/impulsenz/ha-contact-energy-nz/issues). This integration's section has field names and types only, without your name, address, account numbers or usage. Home Assistant adds general details about your system, such as its version and installed custom integrations.

To check without Home Assistant, run `python scripts/probe.py` from a copy of this repository.

## Thanks

The API has been mapped by several community projects, which were used as references: [PeteGoo](https://github.com/PeteGoo/ha-contact-energy), [user01010111](https://github.com/user01010111/ha-contact-energy), [garethcheyne](https://github.com/garethcheyne/ha-contact-energy) and [iamawumpas](https://github.com/iamawumpas/Contact-Energy).

## Licence

[MIT](LICENSE)
