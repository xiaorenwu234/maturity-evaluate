"""OTel Demo Full 业务工作负载（Locust，固定场景统一实验条件）。

与 astronomy_workload 同构（同一 Helm chart），额外覆盖完整版特有的
广告（/api/data）与推荐路径，压测 frontend-proxy → 业务服务链路。
首次在真实集群运行后，请核对端点是否全部 2xx；404 不影响负载生成。
"""
import random
import uuid

from locust import HttpUser, task, between

# OTel Demo 商品 ID（product-catalog 固定数据，与 astronomy 裁剪版一致）
PRODUCT_IDS = ["OLJCESPC7Z", "66VCHSJNUP", "1YMWWN1N4O", "L9ECAV7KIM",
               "2ZYFJ3GM2N", "0PUK6V6EV0", "LS4PSXUNUM", "9SIQT8TOJO", "6E92ZMYYFZ"]


class OtelDemoUser(HttpUser):
    wait_time = between(1, 5)

    @task(10)
    def browse(self):
        self.client.get("/", name="/")
        self.client.get("/api/products", name="/api/products")
        self.client.get(f"/api/products/{random.choice(PRODUCT_IDS)}",
                        name="/api/products/[id]")

    @task(3)
    def browse_ads(self):
        # 完整版 ad / 推荐相关端点；用 catch_response 容忍版本差异
        with self.client.get("/api/data", name="/api/data (ads)",
                             catch_response=True) as resp:
            if resp.status_code in (200, 404):
                resp.success()

    @task(4)
    def cart_flow(self):
        pid = random.choice(PRODUCT_IDS)
        self.client.get(f"/api/products/{pid}", name="/api/products/[id]")
        self.client.post(f"/api/cart?sessionId={uuid.uuid4()}",
                         json={"item": {"productId": pid, "quantity": 1}},
                         name="/api/cart add")
        self.client.get("/api/cart", name="/api/cart")

    @task(2)
    def checkout(self):
        pid = random.choice(PRODUCT_IDS)
        sid = str(uuid.uuid4())
        self.client.post(f"/api/cart?sessionId={sid}",
                         json={"item": {"productId": pid, "quantity": 1}},
                         name="/api/cart add")
        with self.client.post("/api/checkout",
                              json={"email": "loadtest@example.com",
                                    "address": {"streetAddress": "1600 Amphitheatre Parkway",
                                                "city": "Mountain View", "state": "CA",
                                                "country": "United States", "zipCode": "94043"},
                                    "userCurrency": "USD",
                                    "creditCard": {"creditCardNumber": "4432-8015-6152-0454",
                                                   "creditCardCvv": 672,
                                                   "creditCardExpirationMonth": 1,
                                                   "creditCardExpirationYear": 2030}},
                              name="/api/checkout", catch_response=True) as resp:
            if resp.status_code == 200:
                resp.success()
            else:
                resp.failure(f"checkout status {resp.status_code}")
