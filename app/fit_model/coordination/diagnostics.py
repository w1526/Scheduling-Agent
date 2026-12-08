"""Classify bounded scheduling outcomes from facts and solver evidence."""


# 根据试算结果、适配情况与缺失数据判断未排上的原因。供 _formal_diagnosis、_run_simulation 调用。
def diagnose(target_id, result, *, target_fit, missing_routes, global_result=None):
    if missing_routes:
        return 'DATA_REQUIRED'
    if result is None:
        return 'SEARCH_LIMIT'
    selected = any(a['task_id'] == target_id for a in result['assignments'])
    if selected:
        if global_result and global_result['search_complete'] and not any(
                a['task_id'] == target_id for a in global_result['assignments']):
            return 'NOT_SELECTED_IN_GLOBAL_PLAN'
        return 'FEASIBLE_IN_SCOPE'
    if not result['search_complete']:
        return 'SEARCH_LIMIT'
    if target_fit['status'] != 'EVALUATED' or any(
            role['pending'] and not (role['independent'] or role['supervised']) for role in target_fit['roles']):
        return 'DATA_REQUIRED'
    reasons = next((item['reasons'] for item in result['unassigned'] if item['task_id'] == target_id), ())
    if 'BUSINESS_REVIEW' in reasons:
        return 'DATA_REQUIRED'
    if 'NO_ADMISSION_CANDIDATE' in reasons and any(
            role['blocked'] and not role['pending'] and not (role['independent'] or role['supervised'])
            for role in target_fit['roles']):
        return 'ADMISSION_BLOCKED'
    if set(reasons) & {'CURRENT_LOCATION_REQUIRED', 'POSITION_OBSERVATION_AFTER_TIME',
                       'TRANSIT_ARRIVAL_UPDATE_REQUIRED', 'CURRENT_POSITION_ROUTE_REQUIRED'}:
        return 'DATA_REQUIRED'
    if set(reasons) & {'NO_FEASIBLE_COMBINATION_ON_GRID', 'NO_ADMISSION_CANDIDATE'}:
        return 'NO_CANDIDATE_IN_DOMAIN'
    if result['solver_status'] == 'INFEASIBLE' and result.get('required_task_id') == target_id:
        return 'PROVEN_INFEASIBLE_IN_SCOPE'
    return 'DATA_REQUIRED'
