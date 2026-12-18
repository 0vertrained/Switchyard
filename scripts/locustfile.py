"""Load test for the gateway: steady chat traffic, a quarter of it streamed.

    SWITCHYARD_API_KEY=sk-sy-... uv run --group load locust -f scripts/locustfile.py \
        --host http://127.0.0.1:8080 --headless --users 100 --spawn-rate 20 --run-time 2m

Each simulated user sends one request per second, so --users sets requests per second.
Make the key with a high rate limit first (see docs/local-stack.md).
"""

from __future__ import annotations

import os
import random

from locust import FastHttpUser, constant_throughput, task

PROMPTS = [
    "Summarize the attached support ticket in two sentences.",
    "Classify this message as billing, technical or other.",
    "Write a SQL query that counts orders per day.",
    "Extract the dates from: the meeting moved from May 3 to May 10.",
]


class GatewayUser(FastHttpUser):
    wait_time = constant_throughput(1)

    def on_start(self) -> None:
        key = os.environ.get("SWITCHYARD_API_KEY")
        if not key:
            raise RuntimeError("set SWITCHYARD_API_KEY to a gateway key")
        self.headers = {"Authorization": f"Bearer {key}", "X-Switchyard-Task": "load-test"}

    def _body(self, stream: bool) -> dict[str, object]:
        return {
            "model": os.environ.get("SWITCHYARD_MODEL", "default"),
            "messages": [{"role": "user", "content": random.choice(PROMPTS)}],  # noqa: S311
            "temperature": 0.7,
            "stream": stream,
        }

    @task(3)
    def chat(self) -> None:
        self.client.post(
            "/v1/chat/completions", json=self._body(False), headers=self.headers, name="chat"
        )

    @task(1)
    def chat_stream(self) -> None:
        with self.client.post(
            "/v1/chat/completions",
            json=self._body(True),
            headers=self.headers,
            name="chat (stream)",
            catch_response=True,
        ) as response:
            if response.status_code == 200 and not response.text.rstrip().endswith("[DONE]"):
                response.failure("stream did not finish")
