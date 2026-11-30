#!/usr/bin/env python3
"""Updates docs/data.json with the US dollar in Brazilian reais, nominal and inflation-adjusted.

Sources (free, no API key):
  - Central Bank of Brazil, SGS 3698: commercial USD/BRL (selling), monthly average
  - Central Bank of Brazil, SGS 433:  IPCA, monthly change (%)
  - Central Bank of Brazil, SGS 1:    commercial USD/BRL (selling), daily rate (PTAX)
  - FRED (St. Louis Fed), CPIAUCSL: US consumer price index
    (fallbacks: BLS series CUSR0000SA0, the same index, then the CPI implied by
    the previous data.json; US CPI is monthly, so a stale copy costs little)

Standard library only. If a Central Bank source fails or anything returns
something odd, the script exits with an error and the previous data.json is
left untouched.
"""

import csv
import datetime as dt
import io
import json
import sys
import time
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "docs" / "data.json"
SGS = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{code}/dados?formato=json&dataInicial={start}&dataFinal={end}"
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=CPIAUCSL&cosd=1994-01-01"
BLS = "https://api.bls.gov/publicAPI/v1/timeseries/data/CUSR0000SA0?startyear={start}&endyear={end}"
FIRST_MONTH = (1994, 7)  # launch of the real
MIN_MONTHS = 388  # Jul 1994 to Oct 2026; the series only grows


def fetch(url, tries=5, timeout=60):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; real-dolar-ipca/1.0)",
                    "Accept": "application/json, text/csv, */*",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8-sig")
            if body.strip():
                return body
            last = "empty response"
        except Exception as exc:  # flaky network: try again
            last = exc
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"failed to fetch {url}: {last}")


def sgs(code, start, end):
    """Returns [(date, value)] for an SGS series."""
    url = SGS.format(code=code, start=start.strftime("%d/%m/%Y"), end=end.strftime("%d/%m/%Y"))
    rows = json.loads(fetch(url))
    out = []
    for row in rows:
        d, m, y = row["data"].split("/")
        out.append((dt.date(int(y), int(m), int(d)), float(row["valor"])))
    if not out:
        raise RuntimeError(f"SGS series {code} came back empty")
    return out


def next_month(ym):
    y, m = ym
    return (y + 1, 1) if m == 12 else (y, m + 1)


def warn(msg):
    print(f"::warning::{msg}")


def fred_cpi():
    cpi = {}
    for row in csv.DictReader(io.StringIO(fetch(FRED, tries=3, timeout=30))):
        try:
            y, m, _ = row["observation_date"].split("-")
            cpi[(int(y), int(m))] = float(row["CPIAUCSL"])
        except (KeyError, ValueError):
            continue  # month without data (e.g. Oct 2025)
    if len(cpi) < MIN_MONTHS:
        raise RuntimeError(f"FRED CPI too short: {len(cpi)} months")
    return cpi


def bls_cpi(start_year, end_year):
    """CPI-U, seasonally adjusted (the index behind FRED's CPIAUCSL)."""
    body = json.loads(fetch(BLS.format(start=start_year, end=end_year), tries=3, timeout=30))
    if body.get("status") != "REQUEST_SUCCEEDED":
        raise RuntimeError(f"BLS: {body.get('status')} {body.get('message')}")
    cpi = {}
    for row in body["Results"]["series"][0]["data"]:
        if row.get("period", "").startswith("M") and row["period"] != "M13":
            try:
                cpi[(int(row["year"]), int(row["period"][1:]))] = float(row["value"])
            except ValueError:
                continue  # "-" for a month without data
    if not cpi:
        raise RuntimeError("BLS CPI came back empty")
    return cpi


def previous_cpi():
    """US CPI implied by the previous data.json, relative to its base month.

    ipca_cpi / ipca = cpi(month) / cpi(base), so the old file carries the whole
    series; only ratios matter for the adjustment.
    """
    old = json.loads(OUT.read_text(encoding="utf-8"))
    out = {}
    for ym, a, b in zip(old["months"], old["ipca"], old["ipca_cpi"]):
        y, m = ym.split("-")
        out[(int(y), int(m))] = b / a
    if len(out) < MIN_MONTHS:
        raise RuntimeError("previous data.json too short")
    return out


def fill_gaps(cpi):
    """Fills unpublished months by geometric interpolation."""
    months = sorted(cpi)
    cur = months[0]
    while cur < months[-1]:
        if cur not in cpi:
            prev = max(k for k in cpi if k < cur)
            nxt = min(k for k in cpi if k > cur)
            span = (nxt[0] - prev[0]) * 12 + (nxt[1] - prev[1])
            step = (cur[0] - prev[0]) * 12 + (cur[1] - prev[1])
            cpi[cur] = cpi[prev] * (cpi[nxt] / cpi[prev]) ** (step / span)
        cur = next_month(cur)
    return cpi


def us_cpi():
    """US CPI by month. FRED first; if it is down, BLS spliced onto the
    previous data.json; if that fails too, the previous data.json alone."""
    try:
        return fill_gaps(fred_cpi())
    except Exception as exc:
        warn(f"FRED unavailable ({exc}); trying BLS + previous data.json")
    old = previous_cpi()
    try:
        year = dt.date.today().year
        recent = bls_cpi(year - 2, year)
        # Splice on the earliest BLS month, which the old file has with a published value
        anchor = min(k for k in recent if k in old)
        scale = old[anchor] / recent[anchor]
        cpi = {k: v for k, v in old.items() if k < anchor}
        cpi.update({k: v * scale for k, v in recent.items()})
        return fill_gaps(cpi)
    except Exception as exc:
        warn(f"BLS unavailable ({exc}); keeping the US CPI from the previous data.json")
    return old


def build():
    today = dt.date.today()

    usd = {(d.year, d.month): v for d, v in sgs(3698, dt.date(1994, 1, 1), today)}
    ipca_pct = {(d.year, d.month): v for d, v in sgs(433, dt.date(1994, 1, 1), today)}
    daily = sgs(1, today - dt.timedelta(days=45), today)
    cpi = us_cpi()

    # Cumulative IPCA index
    ipca_idx, level = {}, 1.0
    for ym in sorted(ipca_pct):
        level *= 1 + ipca_pct[ym] / 100
        ipca_idx[ym] = level

    base = max(ipca_idx)  # last month with published IPCA: values are in that month's reais
    last_cpi = max(cpi)
    cpi_base = cpi.get(base, cpi[last_cpi])

    months = sorted(ym for ym in usd if ym >= FIRST_MONTH)
    nominal, real_ipca, real_both = [], [], []
    for ym in months:
        i_t = ipca_idx.get(ym, ipca_idx[base])  # current month without IPCA yet: no adjustment
        c_t = cpi.get(ym, cpi[last_cpi])
        r = usd[ym] * ipca_idx[base] / i_t
        nominal.append(round(usd[ym], 4))
        real_ipca.append(round(r, 4))
        real_both.append(round(r / (cpi_base / c_t), 4))

    last_day, last_value = daily[-1]
    data = {
        "base": f"{base[0]:04d}-{base[1]:02d}",
        "months": [f"{y:04d}-{m:02d}" for y, m in months],
        "nominal": nominal,
        "ipca": real_ipca,
        "ipca_cpi": real_both,
        "latest": {"date": last_day.isoformat(), "value": round(last_value, 4)},
    }
    validate(data)
    return data


def validate(data):
    n = len(data["months"])
    if n < MIN_MONTHS:
        raise RuntimeError(f"series too short: {n} months")
    if data["months"][0] != "1994-07":
        raise RuntimeError("series does not start in Jul 1994")
    for key in ("nominal", "ipca", "ipca_cpi"):
        if len(data[key]) != n:
            raise RuntimeError(f"inconsistent length in {key}")
        if not all(0.3 < v < 100 for v in data[key]):
            raise RuntimeError(f"unexpected value in {key}")
    if not 0.3 < data["latest"]["value"] < 100:
        raise RuntimeError("latest rate out of expected range")


def main():
    data = build()
    old = None
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8"))
            old.pop("updated", None)
        except ValueError:
            old = None
    if old == data:
        print("Nothing new: data.json unchanged.")
        return 0
    data["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"data.json updated: {len(data['months'])} months, base {data['base']}, "
          f"latest rate {data['latest']['value']} on {data['latest']['date']}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
