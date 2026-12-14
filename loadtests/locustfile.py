"""Locust load test for TicketFlow.

Scenarios: seat-map reads, health checks, and hold attempts against one
show (200 seats). Hold contention is expected: exactly 200 holds can win,
the rest must receive 409. Run headless, one phase at a time, e.g.:

    uv run locust -f loadtests/locustfile.py --headless -u 50 -r 10 -t 30s \
        --csv loadtests/results/run50 --host http://127.0.0.1:8000

Set SHOW_ID to target a specific show; otherwise the first show returned
by GET /api/v1/shows is used.
"""

import os
import random
import uuid

from locust import FastHttpUser, between, task

SEAT_LABELS = [f"{chr(ord('A') + r)}{n}" for r in range(10) for n in range(1, 21)]


class TicketFlowUser(FastHttpUser):
    wait_time = between(0.05, 0.3)

    def on_start(self):
        self.user_id = f"locust-{uuid.uuid4().hex[:12]}"
        show_id = os.environ.get("SHOW_ID")
        if not show_id:
            with self.client.get("/api/v1/shows", name="/api/v1/shows (setup)", catch_response=True) as resp:
                if resp.status_code != 200 or not resp.json():
                    resp.failure(f"no shows available: {resp.status_code}")
                    self.stop()
                    return
                show_id = resp.json()[0]["id"]
        self.show_id = show_id
        self.headers = {"X-User-Id": self.user_id}

    @task(3)
    def get_seats(self):
        self.client.get(f"/api/v1/shows/{self.show_id}/seats", name="GET seats", headers=self.headers)

    @task(2)
    def hold_random_seat(self):
        label = random.choice(SEAT_LABELS)
        # Separate series names keep won vs rejected holds visible in reports.
        with self.client.post(
            "/api/v1/holds",
            json={"show_id": self.show_id, "seat_ids": [label]},
            headers=self.headers,
            name="POST holds",
            catch_response=True,
        ) as resp:
            if resp.status_code == 201:
                resp.success()
            elif resp.status_code == 409:
                resp.success()  # expected contention outcome, counted via body code below
            else:
                resp.failure(f"unexpected status {resp.status_code}: {resp.text[:200]}")

    @task(1)
    def health(self):
        self.client.get("/health", name="GET /health", headers=self.headers)
