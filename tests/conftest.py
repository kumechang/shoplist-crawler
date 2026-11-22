from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def info_html() -> str:
    return (FIXTURES / "info_sample.html").read_text(encoding="utf-8")


class FakeResponse:
    def __init__(self, status_code=200, text="", json_data=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data
        self.headers = {}

    def json(self):
        return self._json


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """テスト中に、うっかり実際のサイトへ通信しない(通信するコードは、必ず差し替える)。"""
    import requests.adapters

    def blocked(self, request, **kwargs):
        raise RuntimeError(f"テスト中に実通信しようとしました: {request.url}")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", blocked)
