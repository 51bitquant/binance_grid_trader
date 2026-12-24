"""
Optional check before a new grid: wait after a jump in how much people write about the coin.

Uses 7 days of daily mention counts of the AssetFeed API (https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=binance_grid_trader).
The key is read from the ASSETFEED_API_KEY environment variable.
The counts can arrive late, the latest date may be the day before yesterday,
so the check compares the latest dates that did arrive and reacts with a delay.
Mention counts say that a coin is being talked about, not where the price goes.
"""

import math
import os
import time
from threading import Thread

import requests

URL = "https://api.assetfeed.com/api/v2/get_chart_data"
DAYS = 7
REFRESH_SECONDS = 3600
RETRY_SECONDS = 60  # a failed check is asked again soon


def _is_count(value) -> bool:
    return type(value) in (int, float) and 0 <= value < math.inf


def measure_attention(series: list):
    """
    (mentions on the busier of the two latest dates that arrived, daily average of up to
    5 days before them, latest date), or None when there are fewer than 3 days before them.
    """
    points = sorted((p for p in series if _is_count(p["value"])), key=lambda p: p["date"])
    counts = [p["value"] for p in points]
    before = counts[:-2][-5:]

    if len(before) < 3:
        return None

    return max(counts[-2:]), sum(before) / len(before), points[-1]["date"]


def _run_in_thread(job):
    Thread(target=job, daemon=True).start()


class AttentionGuard:
    """
    Answers "should the new grid wait?" without blocking the event engine:
    the request runs in a background thread and a good result is kept for an hour.
    """

    def __init__(self, clock=time.monotonic, run=_run_in_thread):
        self.clock = clock
        self.run = run
        self.result = None  # (coin, expires, (recent, average, latest date) or None, error text)
        self.fetching = False
        self.message = ""

    def should_wait(self, coin: str, ratio: float, min_mentions: int, log) -> bool:
        coin = coin.strip().lower()

        if not coin or ratio <= 0:
            return False

        key = os.environ.get("ASSETFEED_API_KEY", "")
        if not key:
            self._log(log, "Attention check is off: ASSETFEED_API_KEY is not set.")
            return False

        result = self.result
        if not result or result[0] != coin or self.clock() >= result[1]:
            if not self.fetching:
                self.fetching = True
                self.run(lambda: self._fetch(coin, key))
            return True  # wait for the answer, the request gives up after 10 seconds

        _, _, counts, error = result
        if counts is None:
            self._log(log, f"Attention check failed ({error}), placing the grid without it.")
            return False

        recent, average, latest = counts
        wait = recent >= min_mentions and recent >= ratio * average
        verdict = "new grid waits" if wait else "placing the grid"
        self._log(log, f"Attention check: {coin} up to {recent} mentions a day on the two latest dates (to {latest}), "
                  f"{average:.0f} a day before, {verdict}.")
        return wait

    def _fetch(self, coin: str, key: str):
        counts, error = None, ""
        try:
            response = requests.get(
                URL,
                params={"class": "crypto", "identifier": coin, "kind": "mentions", "days": DAYS},
                headers={"Authorization": f"Bearer {key}"},
                timeout=10,
            )
            if response.status_code != 200:
                error = f"HTTP {response.status_code}"
                try:
                    error += f" {response.json()['error']['code']}"
                except Exception:
                    pass
            else:
                data = response.json()["data"]
                # text that is not an exact coin is searched by name and may find another one
                found = data["asset"]["identifier"]
                if found.lower() != coin:
                    error = f"the answer is about {found}, set attention_coin to the coin slug"
                else:
                    counts = measure_attention(data["series"])
                    if counts is None:
                        error = "not enough history"
        except Exception as ex:  # a failed check must never stop the strategy
            error = type(ex).__name__

        keep = REFRESH_SECONDS if counts is not None else RETRY_SECONDS
        self.result = (coin, self.clock() + keep, counts, error)
        self.fetching = False

    def _log(self, log, message: str):
        if message != self.message:
            self.message = message
            log(message)
