"""Per-server background travel preparation, progress and bounded job history."""
from copy import deepcopy
import json
import threading
from uuid import uuid4
from .engine import InputError
from .maps import MapError
from .workflow_contracts import WorkflowError


class TravelJobs:
    def __init__(self, workflow):
        self.workflow = workflow
        self.jobs = {}
        self.jobs_lock = threading.Lock()

    def get(self, job_id):
        """Return an isolated progress snapshot without the internal signature."""
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            return deepcopy({k: v for k, v in job.items() if k != 'signature'}) if job else None

    def start(self,payload,actor):
        self.workflow.allow(actor,'travel_auto')
        if not isinstance(payload,dict):raise InputError('自动通勤参数格式无效')
        signature=json.dumps(payload,ensure_ascii=False,sort_keys=True)
        with self.jobs_lock:
            for job in self.jobs.values():
                if job['status']=='RUNNING':
                    if job['signature']==signature:return dict(job_id=job['job_id'],status='RUNNING')
                    raise WorkflowError('TRAVEL_PREPARATION_BUSY','系统正在计算通勤，请等待当前查询完成后重试')
            if len(self.jobs)>=64:
                for key in list(self.jobs)[:16]:self.jobs.pop(key)
            job_id=uuid4().hex
            self.jobs[job_id]=dict(job_id=job_id,status='RUNNING',signature=signature,progress=dict(message='正在检查需要补齐的通勤路线',done=0,total=0))
        def execute():
            def progress(value):
                with self.jobs_lock:self.jobs[job_id]['progress']=value
            try:
                result=self.workflow.prepare_auto_travel(payload,actor,progress)
                with self.jobs_lock:self.jobs[job_id].update(status='COMPLETE',result=result)
            except (WorkflowError,MapError,InputError) as exc:
                with self.jobs_lock:self.jobs[job_id].update(status='FAILED',error=dict(code=getattr(exc,'code','INVALID_INPUT'),detail=getattr(exc,'detail',str(exc))))
            except Exception:
                with self.jobs_lock:self.jobs[job_id].update(status='FAILED',error=dict(code='TRAVEL_PREPARATION_FAILED',detail='自动通勤计算未完成，请刷新后重试'))
        threading.Thread(target=execute,daemon=True).start()
        return dict(job_id=job_id,status='RUNNING')

