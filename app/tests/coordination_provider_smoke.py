"""Run a small, explicitly budgeted DeepSeek check using isolated synthetic facts."""

import argparse
import json
from pathlib import Path
from time import perf_counter

from fit_model.agent_model import ChatModel
from fit_model.coordination.models import DeepSeekCoordinator
from fit_model.coordination.policy import STABLE
from fit_model.engine import timestamp
from fit_model.workflow import Workflow, WorkflowError
from tests.coordination_gold import SENT_AT


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--daily-calls',type=int,required=True)
    parser.add_argument('--policy',choices=DeepSeekCoordinator.available_policy_versions,default=STABLE)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    path = args.db.resolve()
    if not path.is_relative_to((root/'audit').resolve()) or path.suffix!='.sqlite3' or path.exists():
        parser.error('choose a new .sqlite3 file inside the project audit directory')
    if not 2<=args.daily_calls<=12:
        parser.error('smoke test daily budget must be between 2 and 12 calls')
    config = ChatModel.from_config()
    if not config.public_status()['configured']:
        parser.error('the official DeepSeek Flash configuration is required')
    path.parent.mkdir(parents=True,exist_ok=True)
    workflow = Workflow(path,clock=lambda:timestamp(SENT_AT),automatic_travel=False)
    workflow.setup_intake(dict(request_id='model-smoke',site_id='SYNTHETIC_MODEL_SMOKE',rules_version='smoke-1',
        grid_minutes=15,buffer_minutes=5,rest_minutes=30,max_continuous_minutes=240,travel_counts_as_work=True,
        evidence_ref='SYNTHETIC-SMOKE',verified=True,synthetic_demo=True),'local-admin')
    coordinator = DeepSeekCoordinator(workflow,config,daily_limit=args.daily_calls)
    budget = dict(case_id='synthetic-smoke',operation_id='first',policy_version=args.policy)
    start,end = '2026-10-28T13:00:00+08:00','2026-10-28T14:00:00+08:00'
    context = dict(facts=dict(as_of=SENT_AT,task=dict(service_type='LIFE_CARE',duration_minutes=60,
        time_window=dict(start=start,end=end)),adjustable=[dict(field='start'),dict(field='end')],
        diagnosis=dict(code='NEEDS_LIMITED_SIMULATION',reasons=[],fact_refs=['synthetic-fact'])),results=[])
    began = perf_counter()
    try:
        first = coordinator.decide(context,('simulate_request',),budget)
        if not first['args']['patch']:
            raise WorkflowError('EMPTY_HYPOTHESIS','试算条件为空')
        result = dict(ok=True,result=dict(simulation_id='synthetic-option',code='FEASIBLE_IN_SCOPE',
                                          options=[dict(start=start,end=end)]))
        followup = dict(context,results=[result],previous_tool_turn=dict(call=first['provider_call'],receipt=result),
                        answer=dict(answer_id='synthetic-answer',answer_type='ACCEPT_OPTION',option_id='synthetic-option'))
        coordinator.decide(followup,('save_change_draft',),dict(budget,operation_id='second'))
    except WorkflowError as error:
        print(json.dumps(dict(ok=False,code=error.code,elapsed_seconds=perf_counter()-began,
                              ledger=coordinator.budget_status()),ensure_ascii=True))
        return 1
    print(json.dumps(dict(ok=True,elapsed_seconds=perf_counter()-began,ledger=coordinator.budget_status()),
                     ensure_ascii=True))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
