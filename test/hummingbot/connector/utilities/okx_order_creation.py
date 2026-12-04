import json

from aioresponses import CallbackResult


class OKXOrderCreationMock:
    @property
    def order_creation_request_successful_mock_response(self):
        return {"code": "0", "msg": "", "data": [{"ordId": self.expected_exchange_order_id, "sCode": "0", "sMsg": ""}]}

    def configure_successful_order_creation(self, mock_api, url, request_sent_event):
        def acknowledge(url, **kwargs):
            response = self.order_creation_request_successful_mock_response
            response["data"][0]["clOrdId"] = json.loads(kwargs["data"])["clOrdId"]
            request_sent_event.set()
            return CallbackResult(payload=response)

        mock_api.post(url, callback=acknowledge)
