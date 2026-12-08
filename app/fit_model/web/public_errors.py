"""Public explanations stay separate from diagnostic exception details."""
import re
from ..matching.engine import InputError


FALLBACK_MESSAGE = '暂时无法完成操作，请刷新后重试。如仍无法提交，请联系站点管理员核实。'
CODE_MESSAGES = {
    'AGENT_FORBIDDEN': '无法访问这条对话或资料，请选择本人有权操作的服务对象。',
    'AGENT_BUSY': '正在整理上一条原话，请稍候或停止整理后手动补全。',
    'AGENT_CLOSED': '这段需求已提交或撤回，请新建需求对话。',
    'AGENT_MODEL_OUTPUT': '本次自动整理未完成，原话和草稿已保留，请手动核对。',
    'LOGIN_REQUIRED': '登录已过期，请重新登录后再操作。',
    'LOGIN_FAILED': '账号或密码不正确，请核对后重新输入。',
    'LOGIN_LIMIT': '尝试次数过多，请十五分钟后再试。',
    'FORBIDDEN': '您无法操作这条记录，请刷新后选择本人的服务；如有疑问，请联系站点管理员。',
    'VERSION_CONFLICT': '服务记录已更新，请先刷新并核对最新状态，再继续操作。',
    'IDEMPOTENCY_CONFLICT': '这次提交与上次的内容不同，请刷新并核对记录后再提交。',
    'UNKNOWN_PROPOSAL': '找不到这份服务安排，请刷新后查看最新安排。',
    'STALE_PROPOSAL': '这份安排已更新，请刷新后查看并确认最新安排。',
    'EXPIRED_PROPOSAL': '这份安排已过期，请联系站点管理员重新安排。',
    'CONFIRMATION_STALE': '确认资料已更新，请联系站点管理员重新核实。',
    'CONFIRMATION_REQUIRED': '还有相关人员未确认本次安排，请核对确认进度。',
    'NOT_INITIALIZED': '站点资料尚未准备好，请联系站点管理员。',
    'COMPUTATION_OR_STORAGE_ERROR': '服务暂时无法处理这次请求，请稍后刷新并核对记录；如仍有问题，请联系站点管理员。',
    'MISSING_OR_UNKNOWN_KEY': '提交信息不完整，请刷新页面后重新填写并提交。',
}
DETAIL_MESSAGES = {
    'future service event': '实际时间不能晚于当前时间，请核对实际发生时间后再提交。',
    'unknown assignment': '找不到这条服务安排，请刷新后选择最新安排。',
    'out-of-order service transition; record an exception instead': '填写的时间早于上一条服务记录，请核对实际发生时间；如需更正，请联系站点管理员。',
    'service cannot start in current state': '这项服务的状态已变化，请刷新并核对是否已经开始、结束或取消。',
    'early service start requires a newly confirmed plan': '还未到约定的服务开始时间，请到时再操作；如需提前服务，请联系站点管理员调整安排。',
    'assigned personnel are still in another unfinished service': '还有上一项服务未登记结束，请先核实上一项服务；如需协助，请联系站点管理员。',
    'pre-service validation failed': '本次服务的资格或授权需要重新核实，请联系站点管理员后再开始。',
    'supervision currently invalid': '本次服务所需的带教或监督安排需要核实，请联系站点管理员后再开始。',
    'service has not started': '这项服务尚未开始，请先登记实际开始时间，再提交完工。',
    'completion state required': '请选择本次服务是全部完成、部分完成还是未完成。',
    'completion facts required': '请补充实际完成项目及相关记录后再提交。',
    'service duration must be positive': '结束时间必须晚于开始时间，请核对实际服务时间。',
    'confirmation must bind proposal version': '服务安排已更新，请刷新后重新确认最新安排。',
    'confirmation task is not in proposal': '这项服务已不在当前安排中，请刷新查看最新安排。',
    'worker not assigned': '这项服务尚未安排给您，请刷新查看本人的安排。',
}


# 检查错误文本是否适合直接向用户展示。供 public_error_message 调用。
def safe_public_text(value):
    """Never echo code, IDs, JSON, markup or arbitrary exception text."""
    return (isinstance(value, str) and 0 < len(value.strip()) <= 400
            and bool(re.search(r'[\u3400-\u9fff]', value))
            and not re.search(r'[A-Za-z_{}\[\]<>\r\n]', value))


# 根据错误代码及详情选择对外错误说明。供 respond_error 调用。
def public_error_message(code, detail=None, explicit=None):
    if safe_public_text(explicit):
        return explicit.strip()
    if isinstance(detail, str) and detail in DETAIL_MESSAGES:
        return DETAIL_MESSAGES[detail]
    if isinstance(detail, str) and detail.startswith('Invalid timezone-aware timestamp:'):
        return '实际时间填写不完整，请重新选择日期和时间后再提交。'
    if safe_public_text(detail):
        return detail.strip()
    return CODE_MESSAGES.get(code, FALLBACK_MESSAGE)


# 把开始服务时失败的约束转换成操作提示。供 event.operation 调用。
def service_start_message(checks):
    codes = {c.get('code') for c in checks if c.get('status') == 'FAIL'}
    if 'TIME_WINDOW' in codes:
        return '按当前时间开始，已无法在约定时段内完成服务。请联系站点管理员调整安排；如果是在补录，请填写真实到场时间。'
    if codes & {'AVAILABILITY', 'NO_OVERLAP', 'TRAVEL', 'ENDPOINT_TRAVEL'}:
        return '按当前时间开始，会与工作时段、其他服务或路程安排冲突。请联系站点管理员核实后再开始。'
    if codes & {'DAILY_WORK', 'WEEKLY_WORK', 'CONTINUOUS_WORK'}:
        return '按当前安排继续服务，会超出工作时长或休息要求。请联系站点管理员调整安排。'
    if codes & {'ADMISSION_VALID', 'SUPERVISION_VALID', 'SUPERVISION_COMPLETE'}:
        return '本次服务的人员资格、授权或带教安排需要核实，请联系站点管理员后再开始。'
    return '本次服务安排需要重新核实，暂时无法开始。请联系站点管理员处理。'


class ServiceValidationError(InputError):
    # 同时保存内部校验详情和面向护工的提示。创建 ServiceValidationError 实例时调用。
    def __init__(self, detail, user_message):
        super().__init__(detail)
        self.user_message = user_message


class FieldInputError(InputError):
    # 把输入错误关联到具体表单字段。创建 FieldInputError 实例时调用。
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field
