"""MongoDB storage (users, Heroku workspaces, settings). Heroku API keys are stored encrypted."""
import time

from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient


class DB:
    def __init__(self, uri: str, enc_key: str):
        self.uri = uri
        self.fernet = Fernet(enc_key.encode())
        self.client = None
        self.db = None

    async def init(self):
        self.client = AsyncMongoClient(self.uri, serverSelectionTimeoutMS=15000)
        self.db = self.client.get_default_database("herokubot")
        await self.client.admin.command("ping")
        await self.db.users.create_index("username")
        await self.db.workspaces.create_index("admins")

    # ---------- crypto ----------
    def enc(self, s: str) -> str:
        return self.fernet.encrypt(s.encode()).decode()

    def dec(self, s: str) -> str:
        return self.fernet.decrypt(s.encode()).decode()

    # ---------- users ----------
    async def touch_user(self, u) -> tuple[dict, bool]:
        now = time.time()
        fields = {"name": u.full_name, "username": (u.username or "").lower(),
                  "premium": bool(getattr(u, "is_premium", False)), "last_seen": now}
        doc = await self.db.users.find_one({"_id": u.id})
        if doc is None:
            doc = {"_id": u.id, **fields, "joined": now, "banned": False, "active": None}
            await self.db.users.insert_one(doc)
            return doc, True
        await self.db.users.update_one({"_id": u.id}, {"$set": fields})
        doc.update(fields)
        return doc, False

    async def get_user(self, uid: int) -> dict | None:
        return await self.db.users.find_one({"_id": uid})

    async def find_username(self, username: str) -> dict | None:
        return await self.db.users.find_one({"username": username.lstrip("@").lower()})

    async def get_users(self, ids: list[int]) -> dict[int, dict]:
        if not ids:
            return {}
        return {d["_id"]: d async for d in self.db.users.find({"_id": {"$in": ids}})}

    async def set_user(self, uid: int, **fields):
        await self.db.users.update_one({"_id": uid}, {"$set": fields}, upsert=True)

    async def users_page(self, page: int, size: int) -> list[dict]:
        cur = self.db.users.find().sort("joined", -1).skip(page * size).limit(size)
        return await cur.to_list(length=size)

    async def all_user_ids(self) -> list[int]:
        return [d["_id"] async for d in self.db.users.find({"banned": {"$ne": True}}, {"_id": 1})]

    async def stats(self) -> dict:
        return {"users": await self.db.users.count_documents({}),
                "workspaces": await self.db.workspaces.count_documents({}),
                "banned": await self.db.users.count_documents({"banned": True})}

    async def workspace_owner_ids(self) -> set[int]:
        return {d["_id"] async for d in self.db.workspaces.find({}, {"_id": 1})}

    # ---------- workspaces (one Heroku account per user) ----------
    async def set_workspace(self, owner_id: int, api_key: str, email: str, owner_name: str, monitor: bool):
        await self.db.workspaces.update_one(
            {"_id": owner_id},
            {"$set": {"key": self.enc(api_key), "email": email, "owner_name": owner_name},
             "$setOnInsert": {"admins": [], "monitor": monitor, "created": time.time()}},
            upsert=True)

    async def get_workspace(self, owner_id: int) -> dict | None:
        return await self.db.workspaces.find_one({"_id": owner_id})

    async def delete_workspace(self, owner_id: int):
        await self.db.workspaces.delete_one({"_id": owner_id})

    async def workspaces_for(self, uid: int) -> list[dict]:
        cur = self.db.workspaces.find({"$or": [{"_id": uid}, {"admins": uid}]})
        return await cur.to_list(length=50)

    async def all_workspaces(self, monitor_only: bool = False) -> list[dict]:
        q = {"monitor": True} if monitor_only else {}
        return await self.db.workspaces.find(q).to_list(length=None)

    async def add_admin(self, owner_id: int, admin_id: int):
        await self.db.workspaces.update_one({"_id": owner_id}, {"$addToSet": {"admins": admin_id}})

    async def remove_admin(self, owner_id: int, admin_id: int):
        await self.db.workspaces.update_one({"_id": owner_id}, {"$pull": {"admins": admin_id}})

    async def set_monitor(self, owner_id: int, on: bool):
        await self.db.workspaces.update_one({"_id": owner_id}, {"$set": {"monitor": on}})

    # ---------- settings ----------
    async def logger_chat(self) -> int | None:
        d = await self.db.settings.find_one({"_id": "logger"})
        return d["chat"] if d else None

    async def set_logger_chat(self, chat_id: int):
        await self.db.settings.update_one({"_id": "logger"}, {"$set": {"chat": chat_id}}, upsert=True)
