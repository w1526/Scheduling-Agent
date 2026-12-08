"""Resolve previous module names for existing scripts and test sources."""

from importlib import import_module
from importlib.abc import Loader, MetaPathFinder
from importlib.util import spec_from_loader
import sys


_MODULES = {
    'fit_model.accounts': 'fit_model.core.accounts',
    'fit_model.agent_contracts': 'fit_model.agent.agent_contracts',
    'fit_model.agent_history': 'fit_model.agent.agent_history',
    'fit_model.agent_http': 'fit_model.web.agent_http',
    'fit_model.agent_model': 'fit_model.agent.agent_model',
    'fit_model.agent_privacy': 'fit_model.agent.agent_privacy',
    'fit_model.agent_progress': 'fit_model.agent.agent_progress',
    'fit_model.agent_store': 'fit_model.agent.agent_store',
    'fit_model.agent_workflow': 'fit_model.agent.agent_workflow',
    'fit_model.auto_travel': 'fit_model.travel.auto_travel',
    'fit_model.calculation_comparison': 'fit_model.planner.calculation_comparison',
    'fit_model.care_skills': 'fit_model.matching.care_skills',
    'fit_model.completion_workflow': 'fit_model.delivery.completion_workflow',
    'fit_model.cpsat': 'fit_model.planner.cpsat',
    'fit_model.dispatch': 'fit_model.planner.dispatch',
    'fit_model.engine': 'fit_model.matching.engine',
    'fit_model.evidence_workflow': 'fit_model.delivery.evidence_workflow',
    'fit_model.feedback_workflow': 'fit_model.delivery.feedback_workflow',
    'fit_model.http_routes': 'fit_model.web.http_routes',
    'fit_model.intake': 'fit_model.admission.intake',
    'fit_model.intake_preferences': 'fit_model.admission.intake_preferences',
    'fit_model.languages': 'fit_model.matching.languages',
    'fit_model.map_workflow': 'fit_model.travel.map_workflow',
    'fit_model.maps': 'fit_model.travel.maps',
    'fit_model.notifications': 'fit_model.core.notifications',
    'fit_model.personnel_workflow': 'fit_model.admission.personnel_workflow',
    'fit_model.planning': 'fit_model.planner.planning',
    'fit_model.public_errors': 'fit_model.web.public_errors',
    'fit_model.questions': 'fit_model.matching.questions',
    'fit_model.quote_workflow': 'fit_model.admission.quote_workflow',
    'fit_model.scheduling': 'fit_model.planner.scheduling',
    'fit_model.service_workflow': 'fit_model.delivery.service_workflow',
    'fit_model.storage': 'fit_model.matching.storage',
    'fit_model.task_automation': 'fit_model.planner.task_automation',
    'fit_model.travel_jobs': 'fit_model.travel.travel_jobs',
    'fit_model.workflow_base': 'fit_model.core.workflow_base',
    'fit_model.workflow_contracts': 'fit_model.core.workflow_contracts',
}


class _LegacyImports(MetaPathFinder, Loader):
    # 为旧模块名查找兼容加载器。在解释器查找旧模块时由导入系统调用。
    def find_spec(self, fullname, path=None, target=None):
        if fullname in _MODULES:
            return spec_from_loader(fullname, self)
        return None

    # 导入旧名称对应的现行模块。在 find_spec 找到兼容规则后由导入系统调用。
    def create_module(self, spec):
        return import_module(_MODULES[spec.name])

    # 复用已经初始化的模块对象。在 create_module 返回现行模块后由导入系统调用。
    def exec_module(self, module):
        # The canonical module was initialized by import_module().
        pass


# 向解释器注册旧模块名的兼容规则。由 fit_model 包初始化入口调用。
def register_legacy_imports():
    sys.meta_path.append(_LegacyImports())
