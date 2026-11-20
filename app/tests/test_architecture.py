"""Guard the dependency direction and prevent silent mixin method overrides."""
import ast
from pathlib import Path

from fit_model.workflow import Workflow


def test_business_modules_do_not_depend_on_composition_or_http():
    root = Path(__file__).resolve().parents[1] / 'fit_model'
    modules = ('workflow_base', 'workflow_contracts', 'planning', 'service_workflow',
               'evidence_workflow', 'completion_workflow', 'public_errors', 'notifications', 'intake', 'accounts',
               'map_workflow', 'travel_jobs', 'agent_model', 'agent_contracts', 'agent_store',
               'agent_workflow', 'agent_http', 'agent_progress')
    for name in modules:
        tree = ast.parse((root / f'{name}.py').read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module not in {'workflow', 'server', 'http_routes'}, (
                    f'{name} must not import the composition/HTTP layer')
            if isinstance(node, ast.Import):
                assert not any(alias.name in {'fit_model.workflow', 'fit_model.server',
                                              'fit_model.http_routes'} for alias in node.names)


def test_composed_workflow_has_no_silently_overridden_methods():
    owners = {}
    for cls in Workflow.__mro__[:-1]:
        for name, value in vars(cls).items():
            if callable(value):
                assert name not in owners, f'{cls.__name__}.{name} hides {owners.get(name)}'
                owners[name] = cls.__name__
