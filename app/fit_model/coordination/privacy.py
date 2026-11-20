"""Allowlisted coordination facts and per-call aliases for local object identifiers."""

import re

from ..engine import timestamp
from ..workflow_contracts import WorkflowError
from .simulation import PATCH_FIELDS


POLICY = 'coordination-minimized-v1'
CODE = re.compile(r'[A-Z][A-Z0-9_]{0,63}(?::[A-Z0-9_]{1,40}){0,2}')
SERVICES = frozenset({'LIFE_CARE','COMPANIONSHIP','MOBILITY_ASSISTANCE'})


def _code(value):
    return value if isinstance(value,str) and CODE.fullmatch(value) else None


def _time(value):
    if isinstance(value,str) and len(value)<=35:
        return timestamp(value).isoformat()
    return None


class CoordinationPrivacy:
    def __init__(self):
        self.refs = {}
        self.aliases = {}
        self.counts = {}

    def alias(self, kind, value):
        if not isinstance(value,str) or not value:
            return None
        key = kind, value
        if key not in self.aliases:
            index = self.counts.get(kind,0)+1
            self.counts[kind] = index
            alias = f'{kind}_{index:02}'
            self.aliases[key] = alias
            self.refs[alias] = value
        return self.aliases[key]

    def _option(self, item):
        return dict(start=_time(item['start']),end=_time(item['end']))

    def project(self, context):
        facts = context['facts']
        task = facts['task']
        diagnosis = facts['diagnosis']
        duration = task.get('duration_minutes')
        data = dict(as_of=_time(facts['as_of']), service_type=task['service_type'] if
                    task.get('service_type') in SERVICES else None,
                    window=self._option(task['time_window']), duration_minutes=duration if type(duration) is int else None,
                    required_worker=self.alias('WORKER',task.get('required_worker_id')),
                    adjustable=[item['field'] for item in facts['adjustable'] if item.get('field') in PATCH_FIELDS],
                    diagnosis=dict(code=_code(diagnosis.get('code')),
                                   reasons=[code for value in diagnosis.get('reasons',[]) if (code:=_code(value))],
                                   calculation=self.alias('CALC',diagnosis.get('calculation_id')),
                                   facts=[self.alias('FACT',ref) for ref in diagnosis.get('fact_refs',[])[:12]]),
                    unverified_trial_windows=[self._option(item) for item in facts.get('trial_windows',[])[:3]],
                    simulations=[], questions=[])
        for receipt in context.get('results',[]):
            result = receipt.get('result')
            if not isinstance(result,dict):
                continue
            if result.get('simulation_id'):
                data['simulations'].append(dict(simulation_id=self.alias('SIM',result['simulation_id']),
                                            code=_code(result.get('code')), reserved=False,
                                            options=[self._option(option) for option in result.get('options',[])[:3]]))
            if result.get('question_id') and result.get('expires_at'):
                data['questions'].append(dict(question_id=self.alias('QUESTION',result['question_id']),
                                              expires_at=_time(result['expires_at'])))
        answer = context.get('answer')
        if answer:
            data['answer'] = dict(answer_id=self.alias('ANSWER',answer['answer_id']),
                                  answer_type=_code(answer.get('answer_type')),
                                  option_id=self.alias('SIM',answer.get('option_id')))
        return data

    def _resolve(self, kind, value):
        if not isinstance(value,str) or not value.startswith(kind+'_') or value not in self.refs:
            raise WorkflowError('SCOPE_DENIED','模型引用了本次输入之外的事实或对象',403)
        return self.refs[value]

    def restore_arguments(self, name, args):
        restored = dict(args)
        for key, kind in (('calculation_id','CALC'),('simulation_id','SIM'),('answer_id','ANSWER'),('question_id','QUESTION')):
            if key in restored:
                restored[key] = self._resolve(kind,restored[key])
        for key, kind in (('options','SIM'),('fact_refs','FACT')):
            if key in restored:
                restored[key] = [self._resolve(kind,value) for value in restored[key]]
        if name=='simulate_request' and 'worker_id' in restored['patch']:
            restored['patch'] = dict(restored['patch'],worker_id=self._resolve('WORKER',restored['patch']['worker_id']))
        return restored
