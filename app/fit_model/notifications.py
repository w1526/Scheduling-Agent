"""NotificationMixin: isolated workflow responsibility; writes use the shared transaction boundary."""
import json
from uuid import uuid4
from .engine import canonical
from .scheduling import require


class NotificationMixin:
    def enqueue(self,db,kind,body):
        oid='outbox-'+uuid4().hex
        db.execute('INSERT INTO outbox VALUES(?,?,?,?,?)',(oid,kind,'PENDING',0,canonical(body)))
        return oid


    def notification(self,payload,actor):
        def operation(db):
            row=db.execute("SELECT * FROM outbox WHERE id=? AND kind='NOTICE'",(payload['outbox_id'],)).fetchone()
            require(row is not None,'unknown notification')
            require(payload.get('status') in ('PENDING','DELIVERED') and payload.get('evidence_ref'),'notification receipt or failure evidence required')
            if row['status']=='DELIVERED':return dict(status='DELIVERED')
            db.execute('UPDATE outbox SET status=?,attempts=attempts+1 WHERE id=?',(payload['status'],row['id']))
            return dict(status=payload['status'])
        return self.mutate('notify',payload,actor,operation)


