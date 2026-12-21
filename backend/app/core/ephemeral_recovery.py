"""Request-local proof of a specific 123pan 50006 freeze, never a mode flag."""
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4


def issue(fid):
    return uuid4().hex + sha256(str(fid).encode()).hexdigest()


@dataclass
class Recovery:
    account_id: int = 0
    token: str = ""
    generation: int = -1
    config_hash: str = ""
    invalidated: bool = False

    def matches(self, fid):
        return self.token[32:] == sha256(str(fid).encode()).hexdigest()


current = ContextVar("ephemeral_recovery", default=None)


def scope(aid, drive="123pan"):
    active = current.get()
    return active.token if active and drive == "123pan" and active.account_id == aid else ""
