"""An account-scoped conversation about a versioned conflict resolution offer."""
from hashlib import sha256
import json
import re
from uuid import uuid4

from ..agent.agent_model import ModelUnavailable
from ..agent.agent_privacy import SENSITIVE
from ..core.workflow_contracts import WorkflowError
from ..matching.engine import canonical, timestamp
from ..planner.planning import family_confirmation_mode
from ..planner.scheduling import LOCAL, require
from .conflict_review import REASONS


def period(window):
    start = timestamp(window['start']).astimezone(LOCAL)
    end = timestamp(window['end']).astimezone(LOCAL)
    end_label = f'{end:%H:%M}' if start.date() == end.date() else f'{end.month}月{end.day}日 {end:%H:%M}'
    return f'{start.month}月{start.day}日 {start:%H:%M}–{end_label}'


def option_summary(option):
    return f"方案{option['number']}，{option['label']}，{period(option)}"


class RescheduleChatMixin:
    def _publish_reschedule_offer(self, db, review, snapshot):
        task_id = review['task_id']
        entry = next(e for e in snapshot['tasks'] if e['fit_input']['task']['task_id'] == task_id)
        task = entry['fit_input']['task']
        rows = db.execute("""SELECT body FROM intake_submissions WHERE kind='TASK' AND status='APPROVED'
            AND json_extract(body,'$.entity_id')=? AND json_extract(body,'$.owner_account_id') IS NOT NULL
            ORDER BY rowid DESC""", (task_id,))
        now = timestamp(self.now())
        recipient = next((record for row in rows if
            family_confirmation_mode(record := json.loads(row[0]), task, now)), None)
        if not recipient:
            return
        options = []
        for trial in review['alternatives']:
            assignment = trial['assignment']
            if timestamp(assignment['start']) <= now:
                continue
            patch = dict(trial['patch'], start=assignment['start'], end=assignment['end'])
            roles = assignment['roles']
            worker = None
            if len(roles) == 1:
                worker_id = roles[0]['worker_id']
                worker = snapshot['workers'][worker_id].get('name') or '编号 ' + worker_id + ' 的护工'
                patch['worker_id'] = worker_id
            label = ('保留原服务时段，换一位护工' if trial['kind'] == 'WORKER' else
                     '换个时间，保留原护工' if task.get('required_worker_id') else '调整服务时间')
            options.append(dict(number=len(options)+1, kind=trial['kind'], label=label,
                                start=assignment['start'], end=assignment['end'], worker=worker, patch=patch))
        if not options:
            return
        reason = '、'.join(REASONS[code] for code in review['codes'] if code != 'DISPLACED')
        reason = reason or '原计划的护工在该时段已有确认的服务，无法按原条件完成这次服务'
        offer = dict(id='reschedule-'+uuid4().hex, submission_id=recipient['submission_id'], task_id=task_id,
                     request_version=recipient['version'], review_version=review['version'], revision=review['revision'],
                     original=task['time_window'], reason=reason, options=options, messages=[], selected=None,
                     version=1, created_at=self.now(), status='OPEN')
        db.execute('INSERT OR IGNORE INTO reschedule_conversations VALUES(?,?,?,?,?)',
                   (offer['id'],offer['submission_id'],task_id,offer['review_version'],canonical(offer)))

    @staticmethod
    def _save_reschedule_chat(db, offer):
        offer['version'] += 1
        db.execute('UPDATE reschedule_conversations SET body=? WHERE id=?',(canonical(offer),offer['id']))

    def _reschedule_is_current(self, db, offer, record):
        state = db.execute('SELECT revision,snapshot FROM workflow_state').fetchone()
        review = db.execute('SELECT version,status FROM conflict_reviews WHERE task_id=?',(offer['task_id'],)).fetchone()
        if (record['status'] != 'APPROVED' or record['version'] != offer['request_version'] or not review
            or review['version'] != offer['review_version'] or review['status'] != 'CHANGE_NEEDED'
            or not state or state['revision'] != offer['revision']):
            return False
        task_entry = next((entry for entry in json.loads(state['snapshot'])['tasks']
                          if entry['fit_input']['task']['task_id'] == offer['task_id']), None)
        return bool(task_entry and not task_entry.get('closed') and not task_entry.get('pending_request_change')
                    and any(timestamp(o['start']) > timestamp(self.now()) for o in offer['options']))

    def _reschedule_record(self, db, offer_id, actor):
        row = db.execute("""SELECT c.body AS offer, i.body AS intake FROM reschedule_conversations c
            JOIN intake_submissions i ON i.id=c.submission_id
            WHERE c.id=? AND json_extract(i.body,'$.owner_account_id')=?""",(offer_id,actor)).fetchone()
        if not row:
            raise WorkflowError('NOT_FOUND','找不到这条改约消息。',404)
        record = json.loads(row['intake'])
        self._check_change_owner(db,record,{},actor)
        return json.loads(row['offer']),record

    def _family_reschedule_notices(self, db, actor, records):
        notices = []
        for record in records:
            rows = db.execute('SELECT body FROM reschedule_conversations WHERE submission_id=? ORDER BY rowid DESC',
                              (record['submission_id'],))
            for row in rows:
                offer = json.loads(row['body'])
                if offer['status']=='OPEN' and self._reschedule_is_current(db,offer,record):
                    notices.append(dict(id=offer['id'], elder=record['data'].get('elder_name'),
                                        original=offer['original'], created_at=offer['created_at']))
                    break
        return sorted(notices,key=lambda item:item['created_at'],reverse=True)

    def family_reschedule_notices(self, actor):
        self.allow(actor,'reschedule_conversation')
        with self.connect() as db:
            db.execute('BEGIN')
            records = [json.loads(row[0]) for row in db.execute("""SELECT body FROM intake_submissions
                WHERE kind='TASK' AND status='APPROVED' AND json_extract(body,'$.owner_account_id')=?""",(actor,))]
            visible = [record for record in records if not record.get('agent_origin') or
                       self._agent_request_visible(record,actor,db=db)]
            return self._family_reschedule_notices(db,actor,visible)

    def _reschedule_view(self, db, offer, record):
        status = offer['status']
        if status=='OPEN' and not self._reschedule_is_current(db,offer,record):
            status='STALE'
        if status=='SUBMITTED':
            change = db.execute('SELECT status FROM request_changes WHERE id=?',(offer['change_id'],)).fetchone()
            status = change['status'] if change else status
        options = [dict({key:value for key,value in item.items() if key!='patch'},
                        available=timestamp(item['start'])>timestamp(self.now())) for item in offer['options']]
        messages = [dict(role=m['role'], text=m['text']) for m in offer['messages']]
        return dict(id=offer['id'],version=offer['version'],original=offer['original'],reason=offer['reason'],
                    options=options,selected=offer['selected'],status=status,messages=messages,
                    submission_id=offer['submission_id'])

    def reschedule_chat(self, offer_id, actor):
        self.allow(actor,'reschedule_conversation')
        with self.connect() as db:
            db.execute('BEGIN')
            offer, record = self._reschedule_record(db,offer_id,actor)
            return self._reschedule_view(db,offer,record)

    def _require_open_reschedule(self, db, offer, record, version):
        if offer['status']!='OPEN' or offer['version']!=version or not self._reschedule_is_current(db,offer,record):
            raise WorkflowError('RESCHEDULE_UPDATED','这条改约或对话已更新，请刷新查看。',409)

    def send_reschedule_message(self, payload, actor):
        self.allow(actor,'reschedule_conversation')
        message = payload.get('message')
        key = payload.get('request_id')
        require(isinstance(key,str) and 0<len(key)<=120,'缺少本次消息编号')
        require(isinstance(message,str) and 0<len(message.strip())<=600,'请输入不超过 600 字的消息')
        message = message.strip()
        with self.connect() as db:
            db.execute('BEGIN')
            offer, record = self._reschedule_record(db,payload.get('offer_id'),actor)
            if any(m.get('key')==key for m in offer['messages']):
                return self._reschedule_view(db,offer,record)
            self._require_open_reschedule(db,offer,record,payload.get('version'))
        reply, selected = self._answer_reschedule(offer,record,message)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current, record = self._reschedule_record(db,offer['id'],actor)
            if any(m.get('key')==key for m in current['messages']):
                return self._reschedule_view(db,current,record)
            self._require_open_reschedule(db,current,record,offer['version'])
            current['messages'].extend([dict(role='user',text=message,key=key),dict(role='assistant',text=reply)])
            current['selected'] = selected
            self._save_reschedule_chat(db,current)
            return self._reschedule_view(db,current,record)

    def _answer_reschedule(self, offer, record, message):
        options = [o for o in offer['options'] if timestamp(o['start'])>timestamp(self.now())]
        choices = {o['number']:o for o in options}
        data = record['data']
        private = [data.get(key) for key in ('elder_name','contact_name','phone','location')]
        aliases = {o['worker']:('原护工' if o['kind']=='TIME' and o['label']=='换个时间，保留原护工'
                               else f"方案{o['number']}的护工") for o in options if o.get('worker')}

        def redact(text):
            for name in sorted(aliases,key=len,reverse=True):
                text = text.replace(name,aliases[name])
            for value in sorted({v for v in private if isinstance(v,str) and len(v)>1},key=len,reverse=True):
                text = text.replace(value,'[已隐藏]')
            return SENSITIVE.sub('[已隐藏]',text)

        context = dict(original=offer['original'],reason=offer['reason'],selected=offer['selected'],
                       options=[dict({k:o[k] for k in ('number','label','start','end')},
                                     worker=aliases.get(o['worker'])) for o in options],
                       messages=[dict(role=m['role'],text=redact(m['text'])) for m in offer['messages'][-12:]]+
                                [dict(role='user',text=redact(message))])
        model = self._agent_model
        if model.public_status()['configured'] and hasattr(model,'reschedule_reply'):
            try:
                result = model.reschedule_reply(context)
                reply, option = result['reply'],result['option']
                if (isinstance(reply,str) and 0<len(reply.strip())<=600
                    and (option is None or (type(option) is int and option in choices))):
                    if option is None:
                        return redact(reply.strip()),None
                    return redact(reply.strip())+'\n请核对下方的方案。确认后会提交站点审核。',option
            except (ModelUnavailable,KeyError,TypeError):
                pass
        local = re.fullmatch(r'(?:我(?:想|要)?选|选|选择)?\s*(?:方案|第)?\s*([12一二])(?:个|项|方案)?[。！!\s]*',message)
        number = {'一':1,'二':2}.get(local[1],local[1]) if local else None
        if number and int(number) in choices:
            return f"您选的是{option_summary(choices[int(number)])}。请核对后点确认。",int(number)
        examples = '或'.join(f"“选方案{o['number']}”" for o in options)
        return (f'您可以直接点下方的方案，或回复{examples}。'
                '如果这些安排都不合适，可以请工作人员跟进。'),None

    def decide_reschedule(self, payload, actor):
        def operation(db):
            offer, record = self._reschedule_record(db,payload.get('offer_id'),actor)
            self._require_open_reschedule(db,offer,record,payload.get('version'))
            if payload.get('action')=='decline':
                offer.update(status='DECLINED',selected=None)
            else:
                require(payload.get('action')=='confirm' and type(payload.get('option')) is int,'请明确确认一个改约方案')
                option = next((o for o in offer['options'] if o['number']==payload['option']),None)
                require(option and timestamp(option['start'])>timestamp(self.now()),'该方案已过期，请查看其他安排')
                sid = offer['submission_id']
                _,_,_,entry = self._change_target(db,sid,offer['request_version'])
                task = entry['fit_input']['task']
                mode = family_confirmation_mode(record,task,timestamp(self.now()))
                require(mode,'请由老人本人或已核实的代理人确认')
                change = self.save_request_change(dict(submission_id=sid,expected_request_version=offer['request_version'],
                    patch=option['patch'],source_ref='线上改约对话 '+offer['id']+' '+option_summary(option)),actor,
                    connection=db,verified_conflict_option=True)
                self.submit_request_change(dict(change_id=change['id'],expected_version=change['version'],
                    declaration=True,source=mode,respondent=task['proxy']['identity'] if mode=='PROXY' else None,
                    evidence_ref='本人账号明确选择改约方案 '+offer['id']),actor,connection=db)
                offer.update(status='SUBMITTED', selected=option['number'], change_id=change['id'])
            self._save_reschedule_chat(db,offer)
            return self._reschedule_view(db,offer,record)
        return self.mutate('reschedule_conversation',payload,actor,operation)
