"""NotificationMixin: isolated workflow responsibility; writes use the shared transaction boundary."""
import json
from uuid import uuid4
from ..matching.engine import canonical
from ..planner.scheduling import require


class NotificationMixin:
    # 向待处理消息表写入通知或后台事件。供 _process_personnel_jobs、_stage_evidence 调用。
    def enqueue(self,db,kind,body):
        oid='outbox-'+uuid4().hex
        db.execute('INSERT INTO outbox VALUES(?,?,?,?,?)',(oid,kind,'PENDING',0,canonical(body)))
        return oid


    # 按通知回执更新投递状态。在 workflow_routes 中注册为路由目标。
    def notification(self,payload,actor):
        # 在数据库事务内按通知回执更新投递状态。供 notification 在写事务中执行。
        def operation(db):
            row=db.execute("SELECT * FROM outbox WHERE id=? AND kind='NOTICE'",(payload['outbox_id'],)).fetchone()
            require(row is not None,'unknown notification')
            require(payload.get('status') in ('PENDING','DELIVERED') and payload.get('evidence_ref'),'notification receipt or failure evidence required')
            if row['status']=='DELIVERED':return dict(status='DELIVERED')
            db.execute('UPDATE outbox SET status=?,attempts=attempts+1 WHERE id=?',(payload['status'],row['id']))
            return dict(status=payload['status'])
        return self.mutate('notify',payload,actor,operation)


