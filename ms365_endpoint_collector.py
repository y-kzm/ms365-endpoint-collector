"""Serve Microsoft 365 FQDNs and IP prefixes as JSON and plain-text lists (EDL)."""

import argparse
import asyncio
import datetime as dt
import json
import logging
import os
import socket
import urllib.parse
import urllib.request
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from ipaddress import ip_network
from typing import Annotated, Any, Literal, get_args

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse

logger = logging.getLogger("ms365_endpoint_collector")

FEED_URL = "https://endpoints.office.com"
FEED_TIMEOUT = 30  # seconds
RETRY_INTERVAL = 60  # seconds, used after a failed update

Instance = Literal["Worldwide", "China", "USGovDoD", "USGovGCCHigh", "Germany", "France"]
Kind = Literal["fqdn", "ipv4", "ipv6"]


@dataclass(frozen=True)
class EndpointSet:
    id: int
    service: str | None
    fqdn: tuple[str, ...]
    ipv4: tuple[str, ...]
    ipv6: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    version: str
    sets: tuple[EndpointSet, ...]


@dataclass(frozen=True)
class RefreshOut:
    instance: str
    previous_version: str | None
    latest_remote: str
    updated: bool
    counts: dict[str, int]


@dataclass(frozen=True)
class ListOut:
    instance: str
    version: str
    type: Kind
    items: list[str]


@dataclass(frozen=True)
class MapOut:
    fqdn_query: str
    instance: str
    version: str
    matched_fqdns: list[str]
    ipv4_prefixes: list[str]
    ipv6_prefixes: list[str]


@dataclass(frozen=True)
class ServiceListOut:
    instance: str
    version: str
    services: list[str]


@dataclass(frozen=True)
class ServiceEndpointsOut:
    instance: str
    version: str
    service: str
    endpoint_set_ids: list[int]
    fqdns: list[str]
    ipv4_prefixes: list[str]
    ipv6_prefixes: list[str]


def fetch_json(path: str, client_request_id: str) -> Any:
    """GET a JSON document from the Microsoft endpoint web service."""
    query = urllib.parse.urlencode({"ClientRequestId": client_request_id})
    with urllib.request.urlopen(f"{FEED_URL}/{path}?{query}", timeout=FEED_TIMEOUT) as response:
        return json.load(response)


def parse_sets(data: list[dict[str, Any]]) -> tuple[EndpointSet, ...]:
    """Convert the feed. Raise on bad data so that it never replaces a good list."""
    sets = []
    for entry in data:
        ips = entry.get("ips") or []
        versions = {ip: ip_network(ip).version for ip in ips}
        sets.append(
            EndpointSet(
                id=entry["id"],
                service=entry.get("serviceAreaDisplayName"),
                fqdn=tuple(entry.get("urls") or []),
                ipv4=tuple(ip for ip in ips if versions[ip] == 4),
                ipv6=tuple(ip for ip in ips if versions[ip] == 6),
            )
        )
    if not any(s.fqdn for s in sets) or not any(s.ipv4 for s in sets):
        raise ValueError("feed has no FQDNs or no IPv4 prefixes")
    return tuple(sets)


def collect(sets: list[EndpointSet] | tuple[EndpointSet, ...], kind: Kind) -> list[str]:
    """Return the sorted, unique values of one kind."""
    return sorted({value for s in sets for value in getattr(s, kind)})


def match_fqdn(sets: tuple[EndpointSet, ...], query: str) -> tuple[list[EndpointSet], list[str]]:
    """Find the endpoint sets and published FQDNs for a host name or wildcard pattern.

    Published names that match the query win. If there are none, fall back to
    published wildcards that cover it: contoso.sharepoint.com -> *.sharepoint.com.
    """
    query = query.lower()
    names = collect(sets, "fqdn")
    matched = [n for n in names if fnmatchcase(n.lower(), query)]
    if not matched:
        matched = [n for n in names if fnmatchcase(query, n.lower())]
    return [s for s in sets if not set(matched).isdisjoint(s.fqdn)], matched


class Collector:
    """Keep the latest endpoint list of each instance in memory."""

    def __init__(self, default: Instance = "Worldwide", client_request_id: str | None = None):
        self.default = default
        self.client_request_id = client_request_id or str(uuid.uuid4())
        self.snapshots: dict[Instance, Snapshot] = {}
        self.last_checked: dict[Instance, str] = {}
        self.last_error: dict[Instance, str] = {}
        self._lock = asyncio.Lock()

    async def refresh(self, instance: Instance) -> RefreshOut:
        """Download the list if there is a new version. On failure, keep the old one."""
        async with self._lock:
            try:
                result = await asyncio.to_thread(self._refresh, instance)
            except Exception as e:
                self.last_error[instance] = f"{type(e).__name__}: {e}"
                logger.error("update of %s failed: %s", instance, self.last_error[instance])
                raise
            self.last_checked[instance] = dt.datetime.now(dt.timezone.utc).isoformat()
            self.last_error.pop(instance, None)
            return result

    def _refresh(self, instance: Instance) -> RefreshOut:
        current = self.snapshots.get(instance)
        previous = current.version if current else None
        latest = fetch_json(f"version/{instance}", self.client_request_id)["latest"]
        if not isinstance(latest, str) or not latest:
            raise ValueError(f"unexpected version: {latest!r}")
        if latest == previous:
            return RefreshOut(instance, previous, latest, False, {"inserted": 0})

        sets = parse_sets(fetch_json(f"endpoints/{instance}", self.client_request_id))
        self.snapshots[instance] = Snapshot(latest, sets)
        logger.info("%s updated: %s -> %s", instance, previous, latest)
        inserted = sum(len(s.fqdn) + len(s.ipv4) + len(s.ipv6) for s in sets)
        counts = {"inserted": inserted, "endpoint_sets": len(sets)}
        return RefreshOut(instance, previous, latest, True, counts)

    async def run(self, interval: float) -> None:
        """Keep the default instance and every other loaded instance up to date."""
        while True:
            instances = list(dict.fromkeys([self.default, *self.snapshots]))
            results = await asyncio.gather(
                *(self.refresh(i) for i in instances), return_exceptions=True
            )
            failed = any(isinstance(r, Exception) for r in results)
            await asyncio.sleep(min(interval, RETRY_INTERVAL) if failed else interval)


def create_app(collector: Collector, interval: float = 3600) -> FastAPI:
    """Build the API. The list is kept up to date for as long as the app runs."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(collector.run(interval))
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    app = FastAPI(title="MS365 Endpoint Collector", description=__doc__, lifespan=lifespan)

    def get_instance(instance: Instance | None = None) -> Instance:
        return instance or collector.default

    InstanceDep = Annotated[Instance, Depends(get_instance)]

    def get_snapshot(instance: InstanceDep) -> Snapshot:
        snapshot = collector.snapshots.get(instance)
        if snapshot is None:
            detail = f"No data for {instance} yet. POST /refresh?instance={instance} to load it."
            raise HTTPException(status_code=503, detail=detail)
        return snapshot

    SnapshotDep = Annotated[Snapshot, Depends(get_snapshot)]

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "time": dt.datetime.now(dt.timezone.utc).isoformat(),
            "instances": {
                i: {
                    "version": collector.snapshots[i].version if i in collector.snapshots else None,
                    "last_checked": collector.last_checked.get(i),
                    "last_error": collector.last_error.get(i),
                }
                for i in dict.fromkeys([collector.default, *collector.snapshots])
            },
        }

    @app.post("/refresh")
    async def refresh(instance: InstanceDep) -> RefreshOut:
        try:
            return await collector.refresh(instance)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Update failed: {e}") from e

    @app.get("/endpoints")
    async def list_endpoints(
        instance: InstanceDep,
        snapshot: SnapshotDep,
        type: Kind,
        limit: Annotated[int, Query(ge=1, le=20000)] = 5000,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> ListOut:
        items = collect(snapshot.sets, type)[offset : offset + limit]
        return ListOut(instance, snapshot.version, type, items)

    @app.get("/edl/{type}", response_class=PlainTextResponse)
    async def edl(snapshot: SnapshotDep, type: Kind) -> str:
        return "\n".join(collect(snapshot.sets, type))

    @app.get("/endpoints/map")
    async def map_fqdn(instance: InstanceDep, snapshot: SnapshotDep, fqdn: str) -> MapOut:
        """IP prefixes published together with an FQDN."""
        sets, matched = match_fqdn(snapshot.sets, fqdn)
        return MapOut(
            fqdn_query=fqdn,
            instance=instance,
            version=snapshot.version,
            matched_fqdns=matched,
            ipv4_prefixes=collect(sets, "ipv4"),
            ipv6_prefixes=collect(sets, "ipv6"),
        )

    @app.get("/services")
    async def list_services(instance: InstanceDep, snapshot: SnapshotDep) -> ServiceListOut:
        services = sorted({s.service for s in snapshot.sets if s.service})
        return ServiceListOut(instance, snapshot.version, services)

    @app.get("/services/{service}/endpoints")
    async def get_service_endpoints(
        instance: InstanceDep,
        snapshot: SnapshotDep,
        service: str,
        type: Literal["all", "fqdn", "ipv4", "ipv6"] = "all",
    ) -> ServiceEndpointsOut:
        sets = [s for s in snapshot.sets if s.service == service]
        if not sets:
            raise HTTPException(status_code=404, detail=f"Service not found: {service}")
        return ServiceEndpointsOut(
            instance=instance,
            version=snapshot.version,
            service=service,
            endpoint_set_ids=sorted(s.id for s in sets),
            fqdns=collect(sets, "fqdn") if type in ("all", "fqdn") else [],
            ipv4_prefixes=collect(sets, "ipv4") if type in ("all", "ipv4") else [],
            ipv6_prefixes=collect(sets, "ipv6") if type in ("all", "ipv6") else [],
        )

    @app.get("/dns/resolve")
    def dns_resolve(fqdn: str) -> dict[str, Any]:
        """Resolve a name with this host's DNS resolver."""
        try:
            addrs = {str(info[4][0]) for info in socket.getaddrinfo(fqdn, None)}
        except (OSError, UnicodeError) as e:
            raise HTTPException(status_code=404, detail=f"DNS resolve failed: {e}") from e
        return {
            "fqdn": fqdn,
            "ipv4": sorted(a for a in addrs if ":" not in a),
            "ipv6": sorted(a for a in addrs if ":" in a),
        }

    return app


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env = os.environ.get
    parser = argparse.ArgumentParser(
        prog="ms365-endpoint-collector",
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--instance",
        default=env("M365_INSTANCE", "Worldwide"),
        help=f"default Microsoft 365 instance: {', '.join(get_args(Instance))}",
    )
    parser.add_argument(
        "--interval", type=int, default=3600, help="seconds between update checks (min 60)"
    )
    parser.add_argument(
        "--client-request-id",
        type=uuid.UUID,
        default=env("CLIENT_REQUEST_ID"),
        help="GUID sent to Microsoft; random if not set",
    )
    parser.add_argument("--host", default=env("HOST", "127.0.0.1"), help="address to listen on")
    parser.add_argument("--port", type=int, default=env("PORT", "8000"), help="port to listen on")
    parser.add_argument(
        "--log-level",
        type=str.lower,
        choices=["debug", "info", "warning", "error"],
        default="info",
        help="log verbosity",
    )
    args = parser.parse_args(argv)
    # argparse does not check `choices` for defaults, which may come from the environment.
    if args.instance not in get_args(Instance):
        parser.error(f"unknown instance: {args.instance}")
    return args


def main() -> None:
    args = parse_args()
    logging.basicConfig(format="%(levelname)s: %(name)s: %(message)s")
    logger.setLevel(args.log_level.upper())
    request_id = str(args.client_request_id) if args.client_request_id else None
    app = create_app(Collector(args.instance, request_id), interval=max(60, args.interval))
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)


if __name__ == "__main__":
    main()
