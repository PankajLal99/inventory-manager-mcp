import json
import sqlite3
from contextlib import contextmanager

from .security import digest


class StateError(Exception):
    pass


class StateStore:
    def __init__(self, path: str):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS actions (
                    tenant TEXT NOT NULL, action_id TEXT NOT NULL, subject TEXT NOT NULL,
                    tool TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
                    result TEXT, detail TEXT, PRIMARY KEY (tenant, action_id)
                );
                CREATE TABLE IF NOT EXISTS carts (
                    tenant TEXT NOT NULL, cart_id INTEGER NOT NULL, subject TEXT NOT NULL,
                    customer_id INTEGER NOT NULL, PRIMARY KEY (tenant, cart_id)
                );
                CREATE TABLE IF NOT EXISTS cart_locks (
                    tenant TEXT NOT NULL, cart_id INTEGER NOT NULL, action_id TEXT NOT NULL,
                    PRIMARY KEY (tenant, cart_id)
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def begin(self, identity, action_id, tool, fingerprint, cart_id=None):
        subject = self.subject(identity)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT subject,tool,digest,state,result FROM actions WHERE tenant=? AND action_id=?",
                (identity.tenant_id, action_id),
            ).fetchone()
            if row:
                if row[:3] != (subject, tool, fingerprint):
                    raise StateError("Confirmation action ID was reused for a different operation")
                if row[3] == "completed":
                    return json.loads(row[4])
                if row[3] == "rejected":
                    raise StateError("Operation was rejected before a write; a new confirmation is required")
                raise StateError("Operation is pending or uncertain; operator reconciliation is required")
            if cart_id is not None:
                try:
                    db.execute("INSERT INTO cart_locks VALUES (?,?,?)", (identity.tenant_id, cart_id, action_id))
                except sqlite3.IntegrityError:
                    raise StateError("Another cart operation is pending or requires reconciliation") from None
            db.execute("INSERT INTO actions VALUES (?,?,?,?,?,'pending',NULL,NULL)",
                       (identity.tenant_id, action_id, subject, tool, fingerprint))
        return None

    @staticmethod
    def subject(identity):
        return digest({"sub": identity.sub, "phone": identity.phone,
                       "chat_type": identity.chat_type, "group_id": identity.group_id})

    def attach_cart(self, identity, cart_id, action_id):
        with self.connect() as db:
            db.execute("INSERT INTO carts VALUES (?,?,?,?)",
                       (identity.tenant_id, cart_id, self.subject(identity), identity.credit_customer_id))
            db.execute("INSERT INTO cart_locks VALUES (?,?,?)", (identity.tenant_id, cart_id, action_id))

    def check_cart(self, identity, cart_id):
        with self.connect() as db:
            row = db.execute("SELECT subject,customer_id FROM carts WHERE tenant=? AND cart_id=?",
                             (identity.tenant_id, cart_id)).fetchone()
        if not row or row != (self.subject(identity), identity.credit_customer_id):
            raise StateError("Cart not found or not authorized")

    def finish(self, identity, action_id, result, cart_id=None):
        with self.connect() as db:
            db.execute("UPDATE actions SET state='completed',result=? WHERE tenant=? AND action_id=?",
                       (json.dumps(result), identity.tenant_id, action_id))
            if cart_id is not None:
                db.execute("DELETE FROM cart_locks WHERE tenant=? AND cart_id=? AND action_id=?",
                           (identity.tenant_id, cart_id, action_id))

    def uncertain(self, identity, action_id, detail):
        with self.connect() as db:
            db.execute("UPDATE actions SET state='uncertain',detail=? WHERE tenant=? AND action_id=?",
                       (detail[:500], identity.tenant_id, action_id))

    def reject(self, identity, action_id, cart_id):
        with self.connect() as db:
            db.execute("UPDATE actions SET state='rejected' WHERE tenant=? AND action_id=?",
                       (identity.tenant_id, action_id))
            if cart_id is not None:
                db.execute("DELETE FROM cart_locks WHERE tenant=? AND cart_id=? AND action_id=?",
                           (identity.tenant_id, cart_id, action_id))
