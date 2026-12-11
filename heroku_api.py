"""Heroku Platform API ka chhota async client (official API, password/OTP ki zaroorat nahi)."""
import httpx

API_BASE = "https://api.heroku.com"


class HerokuError(Exception):
    pass


class Heroku:
    def __init__(self, api_key: str):
        self._client = httpx.AsyncClient(
            base_url=API_BASE,
            headers={
                "Accept": "application/vnd.heroku+json; version=3",
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "heroku-manager-telegram-bot",
            },
            timeout=30,
        )

    async def _req(self, method: str, path: str, json=None, headers=None):
        try:
            r = await self._client.request(method, path, json=json, headers=headers)
        except httpx.HTTPError as e:
            raise HerokuError(f"Network error: {e}") from e
        if r.status_code >= 400:
            try:
                msg = r.json().get("message", r.text)
            except ValueError:
                msg = r.text
            if r.status_code == 401:
                msg += " (HEROKU_API_KEY galat ya revoke ho gayi hai)"
            raise HerokuError(f"{r.status_code}: {msg}")
        if not r.content:
            return None
        return r.json()

    # ---------- Account / Apps ----------
    async def account(self):
        return await self._req("GET", "/account")

    async def apps(self):
        return await self._req("GET", "/apps")

    async def app(self, app: str):
        return await self._req("GET", f"/apps/{app}")

    async def set_maintenance(self, app: str, on: bool):
        return await self._req("PATCH", f"/apps/{app}", json={"maintenance": on})

    # ---------- Dynos ----------
    async def dynos(self, app: str):
        return await self._req("GET", f"/apps/{app}/dynos")

    async def restart_all(self, app: str):
        return await self._req("DELETE", f"/apps/{app}/dynos")

    async def restart_dyno(self, app: str, dyno: str):
        return await self._req("DELETE", f"/apps/{app}/dynos/{dyno}")

    async def formation(self, app: str):
        return await self._req("GET", f"/apps/{app}/formation")

    async def scale(self, app: str, updates: list[dict]):
        """updates = [{"type": "web", "quantity": 1}, ...]"""
        return await self._req("PATCH", f"/apps/{app}/formation", json={"updates": updates})

    # ---------- Config vars ----------
    async def config(self, app: str):
        return await self._req("GET", f"/apps/{app}/config-vars")

    async def set_config(self, app: str, values: dict):
        """value None dene par variable delete ho jata hai."""
        return await self._req("PATCH", f"/apps/{app}/config-vars", json=values)

    # ---------- Releases / Deploy ----------
    async def releases(self, app: str, n: int = 10):
        return await self._req(
            "GET", f"/apps/{app}/releases",
            headers={"Range": f"version ..; order=desc, max={n}"},
        )

    async def release(self, app: str, version: str):
        return await self._req("GET", f"/apps/{app}/releases/{version}")

    async def rollback(self, app: str, release_id: str):
        return await self._req("POST", f"/apps/{app}/releases", json={"release": release_id})

    async def redeploy(self, app: str):
        """Current code (slug) ko dobara release karta hai = fresh redeploy + restart."""
        rels = await self.releases(app, 15)
        for r in rels:
            if r.get("status") == "succeeded" and r.get("slug"):
                return await self.rollback(app, r["id"])
        raise HerokuError("Is app ki koi successful release nahi mili (pehle code deploy karo).")

    async def deploy_github(self, app: str, repo: str, branch: str = "main"):
        """Public GitHub repo ke latest code se naya build."""
        repo = repo.replace("https://github.com/", "").strip("/").removesuffix(".git")
        url = f"https://github.com/{repo}/archive/refs/heads/{branch}.tar.gz"
        return await self._req(
            "POST", f"/apps/{app}/builds",
            json={"source_blob": {"url": url, "version": branch}},
        )

    async def builds(self, app: str, n: int = 5):
        return await self._req(
            "GET", f"/apps/{app}/builds",
            headers={"Range": f"created_at ..; order=desc, max={n}"},
        )

    # ---------- Logs ----------
    async def logs(self, app: str, lines: int = 100) -> str:
        session = await self._req(
            "POST", f"/apps/{app}/log-sessions", json={"lines": lines, "tail": False}
        )
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(session["logplex_url"])
            return r.text
