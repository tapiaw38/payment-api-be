"""Small, dependency-free Polar API client (documented HTTP contract)."""
import requests


class PolarAPIError(Exception):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__("polar_api_error")


class PolarClient:
    API_VERSION = "2027-01"

    def __init__(self, access_token: str, server: str = "production", session=None):
        self.access_token = access_token
        self.base_url = "https://sandbox-api.polar.sh" if server == "sandbox" else "https://api.polar.sh"
        self.session = session or requests

    def request(self, method: str, path: str, payload=None):
        response = self.session.request(
            method, self.base_url + path, json=payload,
            headers={"Authorization": f"Bearer {self.access_token}", "Polar-Version": self.API_VERSION},
            timeout=15,
        )
        if response.status_code < 200 or response.status_code >= 300:
            raise PolarAPIError(response.status_code)
        return response.json() if response.content else {}

    def get_product(self, product_id: str):
        return self.request("GET", f"/v1/products/{product_id}")

    def create_checkout(self, payload: dict):
        return self.request("POST", "/v1/checkouts/", payload)

    def update_subscription(self, subscription_id: str, payload: dict):
        return self.request("PATCH", f"/v1/subscriptions/{subscription_id}", payload)

    def cancel_subscription(self, subscription_id: str):
        return self.update_subscription(subscription_id, {"cancel_at_period_end": True})
