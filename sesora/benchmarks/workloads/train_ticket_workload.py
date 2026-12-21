"""TrainTicket 业务工作负载（Locust，固定场景统一实验条件）。

覆盖关键业务路径：登录 -> 查余票 -> 查订单。
注意：TrainTicket 不同版本的网关路径与默认账号略有差异，本文件为
可运行的起始版本，所有请求使用 catch_response 容忍 401/404，
首次在真实集群运行后请核对端点与账号，使其全部返回 2xx。
"""
import random

from locust import HttpUser, task, between

# TODO: 替换为目标集群上有效的测试账号（不同发布版本默认账号不同）
TEST_USER = "fdse_microservices@163.com"
TEST_PASS = "111111"

# 常用起终站点（TrainTicket 内置数据）
STATIONS = ["Shang Hai", "Bei Jing", "Nan Jing", "Hang Zhou", "Su Zhou", "Xi An"]
DATES = ["2025-06-01", "2025-07-15", "2025-08-20"]


class TrainTicketUser(HttpUser):
    wait_time = between(1, 5)

    def on_start(self):
        self.token = None
        with self.client.post("/api/v1/users/login",
                              json={"username": TEST_USER, "password": TEST_PASS},
                              name="/api/v1/users/login", catch_response=True) as resp:
            if resp.status_code == 200:
                try:
                    body = resp.json()
                    self.token = (body.get("data") or {}).get("token")
                    resp.success()
                except ValueError:
                    resp.failure("login non-json")
            else:
                resp.failure(f"login status {resp.status_code}")

    def _headers(self):
        h = {"Content-Type": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    @task(5)
    def query_trips(self):
        frm, to = random.sample(STATIONS, 2)
        date = random.choice(DATES)
        with self.client.get(
                f"/api/v1/travelservice/trips/left?from={frm}&to={to}&date={date}",
                headers=self._headers(), name="/api/v1/travelservice/trips/left",
                catch_response=True) as resp:
            if resp.status_code in (200, 401):
                resp.success()

    @task(3)
    def query_orders(self):
        with self.client.get("/api/v1/orderservice/order",
                             headers=self._headers(),
                             name="/api/v1/orderservice/order",
                             catch_response=True) as resp:
            if resp.status_code in (200, 401):
                resp.success()

    @task(2)
    def query_contacts(self):
        with self.client.get("/api/v1/contactservice/contacts",
                             headers=self._headers(),
                             name="/api/v1/contactservice/contacts",
                             catch_response=True) as resp:
            if resp.status_code in (200, 401):
                resp.success()
