"""Server-only PostgREST adapter. No credentials or upstream response bodies in logs."""
import json
import os
import httpx

from app.pipeline_control import (
    check_response_size, limits, record_store_response, start_store_request,
)


class StoreUnavailable(Exception):
    pass


class StoreQuotaRestricted(StoreUnavailable):
    pass


class StoreConflict(Exception):
    pass


class Store:
    def __init__(self):
        self.url = os.getenv("SUPABASE_URL", "").rstrip("/")
        self.key = os.getenv("SUPABASE_SECRET_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

    async def request(self, method, path, *, params=None, body=None, prefer="return=representation"):
        # Bind credentials to the intended Supabase project, never a request-supplied host.
        if self.url != "https://uzqpndpuqubfygjwnhiv.supabase.co" or not self.key:
            raise StoreUnavailable()
        headers = {"apikey": self.key, "Prefer": prefer}
        # Modern secret keys are API gateway keys, not JWT bearer tokens.
        if not self.key.startswith("sb_secret_"):
            headers["Authorization"] = f"Bearer {self.key}"
        config = limits()
        start_store_request(method, path, params, config)
        status = "transport_error"
        wire_bytes = decoded_bytes = 0
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as client:
                async with client.stream(
                    method, f"{self.url}/rest/v1/{path}", headers=headers, params=params, json=body,
                ) as response:
                    status = response.status_code
                    content = bytearray()
                    try:
                        async for chunk in response.aiter_bytes():
                            decoded_bytes += len(chunk)
                            check_response_size(decoded_bytes, config["response_bytes"])
                            if status < 300:
                                content.extend(chunk)
                    finally:
                        wire_bytes = response.num_bytes_downloaded
            if status == 409:
                raise StoreConflict()
            if status == 402:
                raise StoreQuotaRestricted()
            if status >= 300:
                raise StoreUnavailable()
            return json.loads(content) if content else None
        except (httpx.HTTPError, ValueError) as exc:
            raise StoreUnavailable() from exc
        finally:
            record_store_response(path, status, wire_bytes, decoded_bytes, config)

    async def rpc(self, name, body):
        return await self.request("POST", f"rpc/{name}", body=body)

    async def rows(self, table, *, select="*", limit=50, before=None, filters=None):
        params = {"select": select, "order": "id.desc", "limit": str(limit)}
        if before is not None:
            params["id"] = f"lt.{before}"
        params.update(filters or {})
        return await self.request("GET", table, params=params)

    async def insert(self, table, body):
        return (await self.request("POST", table, body=body))[0]

    async def patch(self, table, row_id, body):
        await self.request(
            "PATCH", table, params={"id": f"eq.{row_id}"}, body=body, prefer="return=minimal",
        )


def get_store():
    return Store()
