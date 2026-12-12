"""Async client for the official Heroku Platform API (+ small GitHub helper)."""
import httpx

API_BASE = "https://api.heroku.com"


class HerokuError(Exception):
    pass


def norm_repo(repo: str) -> str:
    repo = repo.strip().replace("https://github.com/", "").replace("http://github.com/", "")
    repo = repo.replace("github.com/", "").strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    parts = repo.split("/")
    return "/".join(parts[:2])


async def github_default_branch(repo: str, token: str = "") -> str:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "heroku-manager-bot"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(f"https://api.github.com/repos/{repo}", headers=headers)
    if r.status_code == 404:
        raise HerokuError(f"GitHub repo '{repo}' not found. If it is private, set GITHUB_TOKEN on the bot app.")
    if r.status_code >= 400:
        raise HerokuError(f"GitHub error {r.status_code}: {r.text[:200]}")
    return r.json().get("default_branch", "main")


async def github_tarball(repo: str, branch: str, token: str = "") -> str:
    """URL Heroku can download. Private repos: resolve a short-lived signed URL."""
    if not token:
        return f"https://github.com/{repo}/archive/refs/heads/{branch}.tar.gz"
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
               "User-Agent": "heroku-manager-bot"}
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as c:
        r = await c.get(f"https://api.github.com/repos/{repo}/tarball/{branch}", headers=headers)
    if r.status_code in (301, 302, 307) and r.headers.get("location"):
        return r.headers["location"]
    raise HerokuError(f"GitHub tarball error {r.status_code} (check repo/branch/token)")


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
            timeout=60,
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
                msg += " (HEROKU_API_KEY is wrong or revoked)"
            raise HerokuError(f"{r.status_code}: {msg}")
        if not r.content:
            return None
        return r.json()

    async def close(self):
        await self._client.aclose()

    # ---------- Account / apps ----------
    async def account(self):
        return await self._req("GET", "/account")

    async def apps(self):
        return await self._req("GET", "/apps")

    async def app(self, app: str):
        return await self._req("GET", f"/apps/{app}")

    async def create_app(self, name: str | None, region: str, stack: str):
        body = {"region": region, "stack": stack}
        if name:
            body["name"] = name
        return await self._req("POST", "/apps", json=body)

    async def delete_app(self, app: str):
        return await self._req("DELETE", f"/apps/{app}")

    async def rename_app(self, app: str, new: str):
        return await self._req("PATCH", f"/apps/{app}", json={"name": new})

    async def set_stack(self, app: str, stack: str):
        return await self._req("PATCH", f"/apps/{app}", json={"build_stack": stack})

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
        return await self._req("PATCH", f"/apps/{app}/formation", json={"updates": updates})

    # ---------- Config vars ----------
    async def config(self, app: str):
        return await self._req("GET", f"/apps/{app}/config-vars")

    async def set_config(self, app: str, values: dict):
        """A value of None deletes the variable."""
        return await self._req("PATCH", f"/apps/{app}/config-vars", json=values)

    # ---------- Releases / builds ----------
    async def releases(self, app: str, n: int = 10):
        return await self._req("GET", f"/apps/{app}/releases",
                               headers={"Range": f"version ..; order=desc, max={n}"})

    async def release(self, app: str, version: str):
        return await self._req("GET", f"/apps/{app}/releases/{version}")

    async def rollback(self, app: str, release_id: str):
        return await self._req("POST", f"/apps/{app}/releases", json={"release": release_id})

    async def redeploy(self, app: str):
        """Re-release the latest successful slug (fresh release + restart)."""
        for r in await self.releases(app, 15):
            if r.get("status") == "succeeded" and r.get("slug"):
                return await self.rollback(app, r["id"])
        raise HerokuError("No successful release found. Deploy code first.")

    async def create_build(self, app: str, url: str, version: str):
        return await self._req("POST", f"/apps/{app}/builds",
                               json={"source_blob": {"url": url, "version": version}})

    async def build(self, app: str, build_id: str):
        return await self._req("GET", f"/apps/{app}/builds/{build_id}")

    async def build_result(self, app: str, build_id: str) -> str:
        r = await self._req("GET", f"/apps/{app}/builds/{build_id}/result")
        return "\n".join(x.get("line", "") for x in (r or {}).get("lines", []))

    # ---------- Add-ons ----------
    async def addons(self, app: str):
        return await self._req("GET", f"/apps/{app}/addons")

    async def create_addon(self, app: str, plan: str):
        return await self._req("POST", f"/apps/{app}/addons", json={"plan": plan})

    async def delete_addon(self, app: str, addon_id: str):
        return await self._req("DELETE", f"/apps/{app}/addons/{addon_id}")

    # ---------- Domains ----------
    async def domains(self, app: str):
        return await self._req("GET", f"/apps/{app}/domains")

    async def add_domain(self, app: str, hostname: str):
        return await self._req("POST", f"/apps/{app}/domains", json={"hostname": hostname, "sni_endpoint": None})

    async def remove_domain(self, app: str, domain_id: str):
        return await self._req("DELETE", f"/apps/{app}/domains/{domain_id}")

    # ---------- Buildpacks ----------
    async def buildpacks(self, app: str):
        return await self._req("GET", f"/apps/{app}/buildpack-installations")

    async def set_buildpacks(self, app: str, urls: list[str]):
        return await self._req("PUT", f"/apps/{app}/buildpack-installations",
                               json={"updates": [{"buildpack": u} for u in urls]})

    # ---------- Logs ----------
    async def logs(self, app: str, lines: int = 100) -> str:
        session = await self._req("POST", f"/apps/{app}/log-sessions", json={"lines": lines, "tail": False})
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(session["logplex_url"])
            return r.text
