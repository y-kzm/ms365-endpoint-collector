import asyncio
import time

import pytest
from fastapi.testclient import TestClient

import ms365_endpoint_collector as mec

FEED = [
    {
        "id": 1,
        "serviceAreaDisplayName": "Exchange Online",
        "urls": ["outlook.office.com"],
        "ips": ["13.107.6.152/31", "2603:1006::/40"],
    },
    {
        "id": 2,
        "serviceAreaDisplayName": "Exchange Online",
        "urls": ["outlook.office.com", "smtp.office365.com"],
        "ips": ["13.107.6.152/31"],
    },
    {
        "id": 3,
        "serviceAreaDisplayName": "SharePoint",
        "urls": ["*.sharepoint.com"],
        "ips": ["13.107.136.0/22"],
    },
    {"id": 4, "serviceAreaDisplayName": "Common", "urls": ["*.office.com"]},
]


class FakeFeed:
    def __init__(self):
        self.version = "2026010100"
        self.endpoints = FEED
        self.error = None
        self.paths = []

    def __call__(self, path, client_request_id):
        self.paths.append(path)
        if self.error:
            raise self.error
        return {"latest": self.version} if path.startswith("version/") else self.endpoints


@pytest.fixture
def feed(monkeypatch):
    fake = FakeFeed()
    monkeypatch.setattr(mec, "fetch_json", fake)
    return fake


@pytest.fixture
def empty_client(feed):
    # Without a `with` block the lifespan, and so the background update, does not run.
    return TestClient(mec.create_app(mec.Collector()))


@pytest.fixture
def client(empty_client):
    assert empty_client.post("/refresh").status_code == 200
    return empty_client


def test_no_data_yet(empty_client):
    for path in ("/endpoints?type=fqdn", "/edl/ipv4", "/services", "/endpoints/map?fqdn=a"):
        assert empty_client.get(path).status_code == 503


def test_refresh_downloads_only_new_versions(client, feed):
    assert client.post("/refresh").json() == {
        "instance": "Worldwide",
        "previous_version": "2026010100",
        "latest_remote": "2026010100",
        "updated": False,
        "counts": {"inserted": 0},
    }
    feed.version = "2026020100"
    result = client.post("/refresh").json()
    assert (result["previous_version"], result["updated"]) == ("2026010100", True)
    assert feed.paths.count("endpoints/Worldwide") == 2


@pytest.mark.parametrize(
    "bad",
    [
        {"error": OSError("down")},
        {"version": None},
        {"endpoints": []},
        {"endpoints": [{"id": 1, "urls": ["a"], "ips": ["not-an-ip"]}]},
    ],
)
def test_failed_update_keeps_old_list(client, feed, bad):
    before = client.get("/edl/ipv4").text
    feed.version = "2026020100"
    for name, value in bad.items():
        setattr(feed, name, value)
    assert client.post("/refresh").status_code == 502
    assert client.get("/edl/ipv4").text == before
    status = client.get("/health").json()["instances"]["Worldwide"]
    assert status["version"] == "2026010100" and status["last_error"]

    feed.error, feed.endpoints, feed.version = None, FEED, "2026020100"
    assert client.post("/refresh").status_code == 200
    assert client.get("/health").json()["instances"]["Worldwide"]["last_error"] is None


def test_missing_version_is_an_error_on_first_load(empty_client, feed):
    feed.version = None
    assert empty_client.post("/refresh").status_code == 502
    assert empty_client.get("/health").json()["instances"]["Worldwide"]["last_error"]


def test_instances_are_separate(client, feed):
    assert client.get("/edl/fqdn?instance=China").status_code == 503
    client.post("/refresh?instance=China")
    assert client.get("/endpoints?type=ipv4&instance=China").json()["instance"] == "China"
    assert client.post("/refresh?instance=../x").status_code == 422


def test_edl_is_sorted_and_unique(client):
    response = client.get("/edl/ipv4")
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == "13.107.136.0/22\n13.107.6.152/31"
    assert client.get("/edl/ipv6").text == "2603:1006::/40"
    assert client.get("/edl/other").status_code == 422


def test_list_endpoints_paging(client):
    items = client.get("/endpoints?type=fqdn").json()["items"]
    assert len(items) == 4
    assert client.get("/endpoints?type=fqdn&limit=2&offset=1").json()["items"] == items[1:3]


@pytest.mark.parametrize(
    ("query", "matched", "ipv4"),
    [
        ("outlook.office.com", ["outlook.office.com"], ["13.107.6.152/31"]),
        ("Contoso.SharePoint.com", ["*.sharepoint.com"], ["13.107.136.0/22"]),
        ("smtp.*", ["smtp.office365.com"], ["13.107.6.152/31"]),
        ("example.org", [], []),
    ],
)
def test_map(client, query, matched, ipv4):
    result = client.get("/endpoints/map", params={"fqdn": query}).json()
    assert (result["matched_fqdns"], result["ipv4_prefixes"]) == (matched, ipv4)


def test_services(client):
    services = client.get("/services").json()["services"]
    assert services == ["Common", "Exchange Online", "SharePoint"]
    result = client.get("/services/Exchange Online/endpoints?type=ipv6").json()
    assert result["endpoint_set_ids"] == [1, 2]
    assert (result["fqdns"], result["ipv6_prefixes"]) == ([], ["2603:1006::/40"])
    assert client.get("/services/nope/endpoints").status_code == 404


def test_dns_resolve(empty_client):
    result = empty_client.get("/dns/resolve?fqdn=localhost").json()
    assert "127.0.0.1" in result["ipv4"] or "::1" in result["ipv6"]
    assert empty_client.get("/dns/resolve", params={"fqdn": "a" * 64}).status_code == 404


def test_background_update_retries_after_failure(feed, monkeypatch):
    monkeypatch.setattr(mec, "RETRY_INTERVAL", 0.05)
    feed.error = OSError("down")
    with TestClient(mec.create_app(mec.Collector(), interval=3600)) as client:
        deadline = time.monotonic() + 5
        while len(feed.paths) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert client.get("/edl/ipv4").status_code == 503
        feed.error = None
        while client.get("/edl/ipv4").status_code != 200:
            assert time.monotonic() < deadline
            time.sleep(0.01)


def test_background_update_covers_loaded_instances(feed):
    async def run():
        collector = mec.Collector()
        await collector.refresh("China")
        task = asyncio.create_task(collector.run(3600))
        while "Worldwide" not in collector.snapshots or feed.paths.count("version/China") < 2:
            await asyncio.sleep(0.01)
        task.cancel()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_settings_from_environment(monkeypatch):
    monkeypatch.setenv("M365_INSTANCE", "China")
    monkeypatch.setenv("PORT", "8001")
    args = mec.parse_args([])
    assert (args.instance, args.port, args.host) == ("China", 8001, "127.0.0.1")
    monkeypatch.setenv("M365_INSTANCE", "Mars")
    with pytest.raises(SystemExit):
        mec.parse_args([])
