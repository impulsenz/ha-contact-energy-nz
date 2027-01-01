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

Recent usage appears within a minute or so. Hourly history is then imported for the last 90 days, and after that back to 15 months, or as far as Contact has it. This runs in the background and can take from a few minutes to half an hour for each electricity service. If Home Assistant restarts first, it carries on afterwards.

## Energy dashboard

Go to **Settings → Dashboards → Energy → Add consumption**. Pick the statistic named **Contact Energy _number_ consumption**. To include costs, choose **Use an entity tracking the total costs** and pick the matching **cost excl. GST** statistic.

## Graphs of past usage

Add a **Statistics graph** card to a dashboard and pick any of the statistics whose names start with **Contact Energy**. Choose **Change** as the value to show usage or cost per hour, day, week or month.

## What you get

What appears depends on what Contact returns for your account.

| Group | Values |
| --- | --- |
| Hourly history (electricity) | Usage, cost, off-peak usage and cost, free usage |
| Usage sensors | Latest day: usage, cost, off-peak and free. This month and last month: usage and cost |
| Broadband history | GB per day, for up to 15 months |
| Broadband | GB used this billing period, last billing period and on the latest day, if Contact is your provider |
| Rates | Price per kWh and per day for each charge on your latest bill, including GST |
| Billing | Balance, amount due and due date, last payment, latest bill and its period, next bill date and amount |
| Service | Plan name, dates and early termination fee, last meter reading, meter reading dates, ICP number (off by default) |
| Account settings | Payment method, billing frequency, direct debit, SmoothPay, prepay |

### By service

| Service | Usage | Tried on a real account |
| --- | --- | --- |
| Electricity, smart meter | Hourly, daily and monthly | Yes |
| Electricity, older meter | Monthly | Not yet |
| Natural gas and piped LPG | Monthly | Not yet |
| Broadband (fibre, wireless, ADSL, VDSL) | Daily and per billing period | Not yet |
| Solar | Amount sold, rate and credit from the latest bill only | Not yet |
| Prepay | As above, plus days remaining | Not yet |

Each service's total on the latest bill is shown too. Contact Mobile isn't included, as Contact keeps it in a separate app. Services Contact adds later are ignored rather than guessed at.

## Limits

- **It isn't live.** Contact publishes usage a day or more late. The integration checks every 6 hours. For live power you need a hardware monitor.
- **Gas, LPG and older electricity meters have monthly figures only.** They get a statistic with "monthly" in its name, which puts each month's total on the 1st.
- **Usage costs exclude GST**, as they do on Contact's own graphs. They include the daily charge and levies, but not discounts or credits. Rates and bill totals include GST, except solar rates.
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

## Logo

The Contact Energy name and logo are trademarks of Contact Energy Limited. They are used only to identify the service this integration connects to, don't imply any endorsement, and aren't covered by the licence below.

## Licence

[MIT](LICENSE)
